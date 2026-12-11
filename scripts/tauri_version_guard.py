#!/usr/bin/env python3
"""Corta el build cuando un paquete npm `@tauri-apps/*` y su crate de Rust
quedan en minors distintas — el mismo desalineo que `tauri build` rechaza.

El CLI de Tauri, desde tauri-apps/tauri#13993 (CLI 2.x), al compilar mira cada
paquete de Tauri instalado en sus dos mitades —la de npm y la del crate— y, si
no coinciden en **major o minor**, corta con «Found version mismatched Tauri
packages». Las dos mitades de un plugin se publican juntas y la de JS no sirve
sin la de Rust de su misma minor: si se desalinean, la función se rompe en
silencio (le pasó al actualizador del propio Tauri, plugins-workspace#2573).

El problema para este taller es que ese corte **no aparece en el CI**: `app.yml`
corre lint, tipos, pruebas y el candado, pero no `tauri build` —eso pide medio
escritorio instalado—, así que el desalineo sólo muerde al final, en `makepkg`,
cuando la receta corre `bun run tauri build`. Ya rompió y se arregló a mano en
seis aplicaciones. Este guardia hace explícito en el CI exactamente lo que el
CLI haría, para que el desalineo se vea en el PR y no en la ISO.

**Qué compara, igual que el CLI, ni más ni menos** (ver `installed_tauri_packages`
en `crates/tauri-cli/src/info/plugins.rs`):

- `@tauri-apps/api`        ↔ crate `tauri`
- `@tauri-apps/plugin-<x>` ↔ crate `tauri-plugin-<x>`

`@tauri-apps/cli` **no** entra: el CLI no lo compara contra ningún crate (es la
herramienta, no una dependencia del binario). Un par se compara sólo cuando
**las dos mitades están presentes** —el paquete npm instalado y el crate en el
candado—; si falta una, no hay nada que comparar y se saltea, como hace el CLI.

**De dónde salen las versiones:**

- npm: la **resuelta**, que es la que ve `tauri build`. Se lee de
  `node_modules/@tauri-apps/<pkg>/package.json` (lo que el CLI obtiene con
  `npm list`); si no hay `node_modules` —una corrida local sin instalar— se cae
  al `bun.lock` versionado, que bajo `bun install --frozen-lockfile` fija lo
  mismo. Nunca del rango de `package.json`: `^2.8.0` no dice qué se instaló.
- crate: la del candado `Cargo.lock` —`src-tauri/Cargo.lock`, o el de la raíz
  del repo si es un workspace—, que es la resolución real que compila `makepkg`.

Determinístico y sin red: lee archivos ya versionados y no consulta nada.

Fuera de una aplicación Tauri no hay nada que mirar —sin `src-tauri/`, sin
`@tauri-apps/*`, o sin `Cargo.lock`— y el guardia sale en cero diciendo que no
comprobó nada. Lo llaman los cuarenta y pico repositorios de `app.yml`, la
mayoría sin Tauri, así que callarse ahí es parte del trabajo.
"""

import argparse
import json
import os
import re
import sys


def major_minor(version):
    """(major, minor) de una versión, o None si no se puede leer."""
    m = re.match(r"\D*(\d+)\.(\d+)", version or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def installed_npm_versions(repo_dir):
    """Nombre-corto -> versión de cada `@tauri-apps/*` **instalado**, que es lo
    que mira el CLI (`npm list`), no lo que declara el `package.json`: un rango
    como `^2.8.0` no dice qué se instaló, y el CLI compara lo resuelto.

    Primero `node_modules` (lo que ve `tauri build`); después el `bun.lock`
    versionado completa lo que falte —una corrida local sin instalar—, que bajo
    `bun install --frozen-lockfile` fija lo mismo.
    """
    out = {}
    nm = os.path.join(repo_dir, "node_modules", "@tauri-apps")
    if os.path.isdir(nm):
        for nombre in os.listdir(nm):
            pj = os.path.join(nm, nombre, "package.json")
            if os.path.isfile(pj):
                try:
                    with open(pj, encoding="utf-8") as f:
                        v = json.load(f).get("version")
                except (OSError, ValueError):
                    continue
                if v:
                    out[nombre] = v
    for nombre, v in read_bun_lock(repo_dir).items():
        out.setdefault(nombre, v)
    return out


def crate_for(npm_pkg):
    """El crate que el CLI aparea con `@tauri-apps/<npm_pkg>`, o None si ninguno.

    Sólo `api` y los `plugin-<x>` tienen crate asociado; `cli` y los binarios
    por plataforma (`cli-linux-...`) no se comparan contra ningún crate.
    """
    if npm_pkg == "api":
        return "tauri"
    if npm_pkg.startswith("plugin-"):
        return "tauri-plugin-" + npm_pkg[len("plugin-"):]
    return None


def find_cargo_lock(repo_dir):
    """El `Cargo.lock` que gobierna a `src-tauri`: el propio, o el de la raíz
    del workspace subiendo desde `src-tauri` (como hace `get_workspace_dir`)."""
    directo = os.path.join(repo_dir, "src-tauri", "Cargo.lock")
    if os.path.isfile(directo):
        return directo
    # Un miembro de workspace no lleva su candado: vive en la raíz. Se sube
    # desde src-tauri hasta el repositorio buscando el primero que haya.
    d = os.path.join(repo_dir, "src-tauri")
    tope = os.path.abspath(repo_dir)
    while True:
        cand = os.path.join(d, "Cargo.lock")
        if os.path.isfile(cand):
            return cand
        padre = os.path.dirname(os.path.abspath(d))
        if os.path.abspath(d) == tope or padre == os.path.abspath(d):
            break
        d = padre
        if not os.path.abspath(d).startswith(tope):
            break
    return None


def crate_versions(lock_path):
    """nombre -> versión de cada `[[package]]` del `Cargo.lock`."""
    try:
        with open(lock_path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return {}
    out = {}
    for bloque in txt.split("[[package]]"):
        n = re.search(r'name\s*=\s*"([^"]+)"', bloque)
        v = re.search(r'version\s*=\s*"([^"]+)"', bloque)
        if n and v:
            out[n.group(1)] = v.group(1)
    return out


def read_bun_lock(repo_dir):
    """`@tauri-apps/<pkg>` -> versión resuelta, leído del `bun.lock`.

    `bun.lock` es JSONC y cada paquete aparece como `"@tauri-apps/x@1.2.3"`; se
    saca con una expresión y se queda con la primera aparición de cada uno (la
    del árbol de primer nivel)."""
    p = os.path.join(repo_dir, "bun.lock")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return {}
    out = {}
    for name, ver in re.findall(r'@tauri-apps/([a-z0-9-]+)@(\d+\.\d+\.\d+)', txt):
        out.setdefault(name, ver)
    return out


def check(repo_dir):
    """Devuelve (desalineados, saltear_motivo).

    `desalineados` es una lista de (crate, crate_v, npm_pkg, npm_v). Si el
    repositorio no es una aplicación Tauri comprobable, la lista va vacía y
    `saltear_motivo` dice por qué."""
    if not os.path.isfile(os.path.join(repo_dir, "package.json")):
        return [], "no hay package.json"
    if not os.path.isdir(os.path.join(repo_dir, "src-tauri")):
        return [], "no hay src-tauri/ (no se compila con tauri build)"
    instalados = installed_npm_versions(repo_dir)
    comparables = {p: v for p, v in instalados.items() if crate_for(p)}
    if not comparables:
        return [], "no hay paquetes @tauri-apps/* con crate asociado instalados"
    lock = find_cargo_lock(repo_dir)
    if not lock:
        return [], "no hay Cargo.lock; no se puede saber qué crate se compila"

    crates = crate_versions(lock)

    desalineados = []
    for npm_pkg, npm_v in sorted(comparables.items()):
        crate = crate_for(npm_pkg)
        crate_v = crates.get(crate)
        if crate_v is None:
            # Falta la mitad de Rust: el CLI tampoco compara ese par.
            continue
        if major_minor(crate_v) != major_minor(npm_v):
            desalineados.append((crate, crate_v, f"@tauri-apps/{npm_pkg}", npm_v))
    return desalineados, None


def main(argv=None):
    opciones = argparse.ArgumentParser(description=__doc__)
    opciones.add_argument(
        "--repo-dir",
        default=".",
        help="Raíz del repositorio a comprobar (por omisión, el actual).",
    )
    elegido = opciones.parse_args(argv)

    desalineados, saltear = check(elegido.repo_dir)

    if saltear:
        print(f"No es una aplicación Tauri comprobable ({saltear}); nada que mirar.")
        return 0

    if not desalineados:
        print("Las versiones npm y crate de Tauri están en la misma minor.")
        return 0

    # El mismo corte que daría `tauri build`, con el par nombrado para que el
    # arreglo sea obvio: alinear la minor del `package.json` (y correr el
    # install) o la del `Cargo.lock` (`cargo update -p <crate>`), la que esté
    # atrás.
    detalle = "\n".join(
        f"  {crate} {crate_v} != {npm} {npm_v}"
        for crate, crate_v, npm, npm_v in desalineados
    )
    print(
        "::error::Paquetes de Tauri desalineados entre npm y crate. `tauri "
        "build` cortaría acá: la mitad de npm y la de Rust tienen que estar en "
        "la misma minor.\n" + detalle
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
