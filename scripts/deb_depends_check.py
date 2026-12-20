#!/usr/bin/env python3
"""Compara las dependencias `.deb` que una aplicación **declara** contra las
bibliotecas que su binario **de verdad enlaza**, y marca las divergencias.

Una aplicación Tauri lista sus dependencias de sistema a mano en
`src-tauri/tauri.conf.json`, bajo `bundle.linux.deb.depends`. Esa lista decide
qué instala `apt` cuando alguien baja el `.deb`. Mantenerla a mano se desacopla
de lo que el binario enlaza de verdad, en las dos direcciones:

- **De menos** (un `.so` enlazado sin su paquete declarado): el `.deb` instala
  sin esa biblioteca y la aplicación no arranca, o se cae al abrir la función
  que la usa. Es el caso grave: un paquete roto en destino. Por eso **corta**.
- **De más** (un paquete de biblioteca declarado que el binario no enlaza):
  arrastra una dependencia que no hace falta. No rompe nada, así que **sólo
  avisa**. Hoy las veinte aplicaciones divergen por acá —la plantilla `vapp`
  copió diez `.deb` sin relación con lo que enlazan—; limpiarlas es trabajo de
  seguimiento, un PR por aplicación, no de este guardia.

Esto es justo lo que el skill `system-deps` hace a mano en local
(`readelf -d <bin> | grep NEEDED` + mapear cada *soname* a su paquete), pero
automático y dentro del CI, para que la divergencia se vea sin que nadie corra
el skill.

**Dónde corre.** En `build-deb.yml`, después de `tauri build`: ahí ya existe el
ELF real que se empaqueta —sin un build de más— y el runner es Debian, con
`dpkg` para mapear *soname* → paquete. No en `app.yml`: ese flujo corre por PR
pero **no** compila el binario de release (sólo `cargo` para pruebas y
cobertura), así que no hay ELF que mirar sin agregar un build de release a cada
PR de las veinte aplicaciones. El ELF que deja `cargo`/`tauri build` tiene los
mismos `NEEDED` que el que se empaqueta: Tauri no reenlaza, sólo lo envuelve.

**Qué NO se juzga, a propósito:**

- Los paquetes que **no son bibliotecas** —herramientas (`desktop-file-utils`,
  `xdg-utils`), datos (`hicolor-icon-theme`, `shared-mime-info`), servicios
  (`udisks2`, `dbus`), activación por D-Bus (`vasak-accounts`), plugins de
  GStreamer— se declaran a propósito y **nunca** aparecen como un `NEEDED`.
  `readelf` no tiene nada que decir sobre ellos, así que el chequeo de «de más»
  **sólo** mira paquetes que de verdad traen una biblioteca compartida (se
  comprueba contra el sistema, no por el nombre: `libglib2.0-bin` y
  `libarchive-tools` empiezan con `lib` y no son bibliotecas). Un paquete de
  biblioteca declarado que no está instalado en el runner de build no se puede
  juzgar y no se marca: conservador hacia el lado de no inventar un «de más».
- La **base del sistema** (`libc6`, `libgcc-s1`, `libstdc++6`): el toolchain de
  C/C++ la provee siempre y no se declara a mano (ni `tauri build` ni
  `dpkg-shlibdeps` la listan en estas recetas). Se excluye de los dos lados para
  no inventar una falta (`libc` enlazada y «no declarada») ni una sobra.

**Correrlo en local** (el lado Arch lo cubre `system-deps` con `pacman -F`; esto
es el lado Debian del mismo chequeo, pensado para un entorno con `dpkg`):

    # con el binario de release ya compilado:
    python3 deb_depends_check.py \\
        --tauri-conf ruta/al/repo/src-tauri/tauri.conf.json \\
        --binary ruta/al/repo/src-tauri/target/release/<app>

Sin `--binary` lo busca solo en `--release-dir` (por omisión
`src-tauri/target/release`). `--solo-avisar` baja la falta a aviso y no corta,
por si hiciera falta una válvula durante el despliegue del guardia.

La lógica de comparación —`compare_depends`— es pura y no toca disco ni procesos:
recibe las deps declaradas, la lista de *sonames* `NEEDED` y el mapa
*soname* → paquete, y devuelve las divergencias. Todo el `readelf`, el `dpkg` y
el parseo del `tauri.conf.json` es I/O alrededor de ella.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import namedtuple

# La base del sistema que el toolchain de C/C++ provee siempre y que estas
# recetas no declaran a mano. Se excluye de los dos lados del chequeo: ni cuenta
# como falta si el binario la enlaza sin declararla, ni como sobra si se declara.
BASE_SYSTEM_PACKAGES = frozenset(
    {
        "libc6",
        "libgcc-s1",
        "libstdc++6",
    }
)

# El resultado de la comparación pura.
#   missing  -> paquetes enlazados por el binario y NO declarados (la falta).
#   extra    -> paquetes declarados que el binario NO enlaza (la sobra, cruda:
#               el I/O todavía la acota a paquetes de biblioteca antes de avisar).
#   unmapped -> sonames NEEDED que no se pudieron atribuir a ningún paquete.
#   linked   -> paquetes que el binario sí enlaza (los mapeados).
Divergence = namedtuple("Divergence", ["missing", "extra", "unmapped", "linked"])


def compare_depends(declared, needed_sonames, soname_to_package):
    """Compara lo declarado contra lo enlazado. **Lógica pura, sin I/O.**

    - `declared`: conjunto de nombres de paquete `.deb` declarados (ya
      normalizados: sin restricción de versión, sin alternativas, sin arch).
    - `needed_sonames`: lista de *sonames* `NEEDED` que sacó `readelf` del ELF.
    - `soname_to_package`: mapa *soname* → nombre de paquete, o `None` si ese
      *soname* no se pudo atribuir a ningún paquete.

    Devuelve un `Divergence`. Un *soname* sin paquete (`None` en el mapa, o
    ausente) va a `unmapped` y **no** se cuenta como falta: no se puede afirmar
    que falta un paquete que no se sabe nombrar.
    """
    declared = set(declared)
    linked = set()
    unmapped = []
    for soname in needed_sonames:
        package = soname_to_package.get(soname)
        if package:
            linked.add(package)
        else:
            unmapped.append(soname)
    missing = linked - declared
    extra = declared - linked
    return Divergence(
        missing=sorted(missing),
        extra=sorted(extra),
        unmapped=sorted(set(unmapped)),
        linked=sorted(linked),
    )


# ── I/O: leer el tauri.conf.json ────────────────────────────────────────────


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _deb_section(conf):
    """El dict `bundle.linux.deb` de una config, o `{}` si no está.

    Cada tramo tolera `null` (`... or {}`): una config con `"linux": null` es
    válida para Tauri y no debe hacer explotar al guardia."""
    return ((conf.get("bundle") or {}).get("linux") or {}).get("deb") or {}


def load_declared_depends(tauri_conf_path):
    """La lista **cruda** de `bundle.linux.deb.depends` efectiva.

    La configuración de Linux (`tauri.linux.conf.json`, al lado de la base)
    **pisa** a la base, igual que hace Tauri al compilar —y que
    `release_version.bundled_version` ya replica para la versión—: si la de
    Linux declara `depends` (aunque sea `null`), gana; si no, manda la base.

    `depends` ausente o en `null` se trata como lista vacía: Tauri lo acepta
    (el campo es opcional) y un `.deb` sin dependencias declaradas no está roto.
    """
    depends = _deb_section(_read_json(tauri_conf_path)).get("depends")
    linux_path = os.path.join(
        os.path.dirname(os.path.abspath(tauri_conf_path)),
        "tauri.linux.conf.json",
    )
    if os.path.isfile(linux_path):
        linux_deb = _deb_section(_read_json(linux_path))
        if "depends" in linux_deb:
            depends = linux_deb.get("depends")
    return list(depends or [])


def normalize_depends(raw_depends):
    """Lista cruda de `depends` → conjunto plano de nombres de paquete.

    Cada entrada puede traer una restricción de versión
    (`libgtk-3-0t64 (>= 3.24)`), alternativas (`libsoup2.4-1 | libsoup-3.0-0`) o
    un calificador de arquitectura (`libfoo:any`). Se parte en alternativas, se
    saca el `(...)` y el `:arch`, y se junta todo en un conjunto plano: para la
    comparación alcanza con «está declarado o no». Tratar las alternativas como
    declaradas es a propósito —lenient hacia no inventar una falta que cortaría
    un release válido—; hoy ninguna receta del taller usa `|`.
    """
    names = set()
    for entry in raw_depends:
        for alternative in str(entry).split("|"):
            name = re.sub(r"\(.*?\)", "", alternative).strip()
            name = name.split(":")[0].strip()
            if name:
                names.add(name)
    return names


def parse_declared_depends(tauri_conf_path):
    """Nombres de paquete declarados, normalizados (I/O + normalización)."""
    return normalize_depends(load_declared_depends(tauri_conf_path))


# ── I/O: leer el ELF y mapear sonames a paquetes ────────────────────────────


def read_needed_sonames(binary_path, readelf="readelf"):
    """Los *sonames* `NEEDED` del ELF, con `readelf -d` (nunca `ldd`: `ldd`
    resuelve transitivas y **ejecuta** el binario)."""
    salida = subprocess.run(
        [readelf, "-d", binary_path],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # Línea: " 0x0001 (NEEDED)  Shared library: [libgtk-3.so.0]"
    return re.findall(r"\(NEEDED\)[^\[]*\[([^\]]+)\]", salida)


def ldconfig_paths(ldconfig="ldconfig"):
    """Mapa *soname* → ruta del `.so`, leído de la caché de `ldconfig -p`."""
    salida = subprocess.run(
        [ldconfig, "-p"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rutas = {}
    for linea in salida.splitlines():
        # "\tlibgtk-3.so.0 (libc6,x86-64) => /usr/lib/x86_64-linux-gnu/libgtk-3.so.0"
        emparejado = re.match(r"\s*(\S+)\s+\(.*?\)\s*=>\s*(\S+)", linea)
        if emparejado:
            rutas.setdefault(emparejado.group(1), emparejado.group(2))
    return rutas


def dpkg_owner(path, dpkg="dpkg"):
    """El paquete dueño de un archivo, con `dpkg -S`, o `None` si ninguno."""
    try:
        salida = subprocess.run(
            [dpkg, "-S", path],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return None
    primera = salida.splitlines()[0] if salida else ""
    # "libgtk-3-0t64:amd64: /usr/lib/.../libgtk-3.so.0" -> primer token de paquete.
    emparejado = re.match(r"\s*([^:,\s]+)", primera)
    return emparejado.group(1) if emparejado else None


def map_sonames_to_packages(sonames, ldconfig="ldconfig", dpkg="dpkg"):
    """Mapa *soname* → paquete para cada *soname* `NEEDED`.

    Resuelve el *soname* a su ruta con `ldconfig -p` y la ruta a su paquete con
    `dpkg -S`. Un *soname* que no está en la caché, o cuya ruta no pertenece a
    ningún paquete, queda en `None` (lo recoge `compare_depends` como no
    atribuido).
    """
    rutas = ldconfig_paths(ldconfig=ldconfig)
    mapa = {}
    for soname in sonames:
        ruta = rutas.get(soname)
        mapa[soname] = dpkg_owner(ruta, dpkg=dpkg) if ruta else None
    return mapa


def package_owns_shared_library(package, dpkg="dpkg"):
    """¿El paquete trae alguna biblioteca compartida? (`dpkg -L` + un `.so.N`).

    Decide si un paquete declarado es «de biblioteca» —y por lo tanto si tiene
    sentido decir que el binario podría enlazarlo— mirando sus archivos, no su
    nombre. Un paquete que no está instalado no se puede inspeccionar y devuelve
    `False`: no se marca como sobra algo que no se puede juzgar.
    """
    try:
        salida = subprocess.run(
            [dpkg, "-L", package],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return False
    for linea in salida.splitlines():
        if re.search(r"\.so\.\d", linea.strip()):
            return True
    return False


def discover_binary(release_dir):
    """El único ELF ejecutable en la raíz de `release_dir`, o un error claro.

    `tauri build` deja el binario de la aplicación como
    `src-tauri/target/release/<app>`. Los subdirectorios (`deps/`, `build/`,
    `incremental/`) no se miran: ahí viven artefactos intermedios, no el binario
    que se empaqueta.
    """
    candidatos = []
    try:
        entradas = os.listdir(release_dir)
    except OSError:
        return []
    for nombre in sorted(entradas):
        ruta = os.path.join(release_dir, nombre)
        if not os.path.isfile(ruta) or not os.access(ruta, os.X_OK):
            continue
        try:
            with open(ruta, "rb") as handle:
                if handle.read(4) == b"\x7fELF":
                    candidatos.append(ruta)
        except OSError:
            continue
    return candidatos


# ── Orquestación ────────────────────────────────────────────────────────────


def run(tauri_conf, binary, release_dir):
    """Hace el I/O y devuelve `(Divergence, missing, extra_libs)` ya acotados.

    `missing` y `extra_libs` son las listas que se van a reportar: `missing` sin
    la base del sistema; `extra_libs` sin la base y acotada a paquetes que de
    verdad traen una biblioteca compartida.
    """
    declared = parse_declared_depends(tauri_conf)
    needed = read_needed_sonames(binary)
    soname_map = map_sonames_to_packages(needed)
    divergence = compare_depends(declared, needed, soname_map)

    missing = [p for p in divergence.missing if p not in BASE_SYSTEM_PACKAGES]
    extra_libs = [
        p
        for p in divergence.extra
        if p not in BASE_SYSTEM_PACKAGES and package_owns_shared_library(p)
    ]
    return divergence, missing, extra_libs


def main(argv=None):
    opciones = argparse.ArgumentParser(description=__doc__)
    opciones.add_argument(
        "--tauri-conf",
        default="src-tauri/tauri.conf.json",
        help="Ruta del tauri.conf.json de la aplicación.",
    )
    opciones.add_argument(
        "--binary",
        default=None,
        help="Ruta del binario de release. Sin esto, se busca en --release-dir.",
    )
    opciones.add_argument(
        "--release-dir",
        default="src-tauri/target/release",
        help="Dónde buscar el binario si no se pasa --binary.",
    )
    opciones.add_argument(
        "--solo-avisar",
        action="store_true",
        help="No cortar aunque falte una dependencia; sólo avisar.",
    )
    elegido = opciones.parse_args(argv)

    if not os.path.isfile(elegido.tauri_conf):
        print(
            f"No hay {elegido.tauri_conf}; esto no produce un bundle .deb. "
            "Nada que comprobar."
        )
        return 0

    binary = elegido.binary
    if not binary:
        candidatos = discover_binary(elegido.release_dir)
        if not candidatos:
            print(
                f"::error::No se encontró ningún binario de release en "
                f"{elegido.release_dir}. ¿Corrió `tauri build`?"
            )
            return 1
        if len(candidatos) > 1:
            print(
                "::error::Hay más de un binario de release en "
                f"{elegido.release_dir}; pasá cuál con --binary:\n  "
                + "\n  ".join(candidatos)
            )
            return 1
        binary = candidatos[0]

    divergence, missing, extra_libs = run(
        elegido.tauri_conf, binary, elegido.release_dir
    )

    # La sobra (de biblioteca): sólo avisa, nunca corta.
    if extra_libs:
        print(
            "::warning::Paquetes de biblioteca declarados en "
            "bundle.linux.deb.depends que este binario no enlaza (sobran; no "
            "rompen, conviene revisarlos):\n  " + "\n  ".join(extra_libs)
        )

    # Los sonames sin paquete: informativo. No deciden nada, pero si son muchos
    # puede estar fallando el mapeo (p. ej. una lib fuera de la caché de
    # ldconfig), y conviene que se vea.
    if divergence.unmapped:
        print(
            "::warning::Sonames NEEDED que no se pudieron atribuir a un "
            "paquete (no se cuentan como falta):\n  "
            + "\n  ".join(divergence.unmapped)
        )

    if not missing:
        if divergence.unmapped:
            # Hubo sonames sin paquete: no se puede afirmar que no falta nada,
            # sólo que no falta nada entre los que sí se mapearon.
            print(
                "No falta ningún paquete entre los que se pudieron mapear "
                "(ver el aviso de sonames sin paquete, arriba)."
            )
        else:
            print(
                "Las dependencias .deb declaradas cubren todo lo que el "
                "binario enlaza."
            )
        return 0

    # La falta: un `.so` enlazado sin su paquete declarado. El `.deb` instalaría
    # sin esa biblioteca y la aplicación se rompería en destino. Corta, salvo
    # --solo-avisar.
    print(
        "::error::Paquetes que el binario enlaza y no están en "
        "bundle.linux.deb.depends. El .deb se instalaría sin ellos y la "
        "aplicación se rompería:\n  " + "\n  ".join(missing)
    )
    return 0 if elegido.solo_avisar else 1


if __name__ == "__main__":
    sys.exit(main())
