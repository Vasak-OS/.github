#!/usr/bin/env python3
"""Pruebas de `tauri_version_guard.py`.

El guardia corre justo antes de empaquetar y su único trabajo es dejar pasar o
cortar, así que lo que importa es que **no corte de más ni de menos**: tiene que
cortar exactamente en los pares que `tauri build` rechazaría, y callarse en todo
lo demás —otras minors que igualan, paquetes sin crate como `cli`, repositorios
que ni siquiera son aplicaciones Tauri—. Un corte de más bloquea un PR sano; un
corte de menos deja que el desalineo llegue a la ISO, que es lo que el guardia
vino a evitar.

Los casos no son hipotéticos: el desalineo de `plugin-dialog` (crate 2.8 contra
npm 2.9) es el que rompía `vasak-mail` y `vasak-text` el día que se escribió
esto, y el de `plugin-fs` el de `vasak-desktop`.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

import tauri_version_guard as guard


def build_repo(
    directory,
    *,
    package_deps=None,
    crates=None,
    node_modules=None,
    bun_lock=None,
    with_src_tauri=True,
    lock_at_root=False,
):
    """Arma un repositorio de mentira en `directory`.

    - `package_deps`: {nombre-corto: rango} de los `@tauri-apps/*` del package.json.
    - `crates`: {nombre-de-crate: versión} que irá al Cargo.lock.
    - `node_modules`: {nombre-corto: versión} instalado (lo que ve tauri build).
    - `bun_lock`: {nombre-corto: versión} para el bun.lock (fallback sin install).
    - `with_src_tauri`: si existe el directorio src-tauri/.
    - `lock_at_root`: pone el Cargo.lock en la raíz (workspace) y no en src-tauri/.
    """
    root = Path(directory)
    if package_deps is not None:
        deps = {f"@tauri-apps/{k}": v for k, v in package_deps.items()}
        (root / "package.json").write_text(json.dumps({"dependencies": deps}))
    if with_src_tauri:
        (root / "src-tauri").mkdir(parents=True, exist_ok=True)
    if crates is not None:
        bloques = "".join(
            f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n' for n, v in crates.items()
        )
        destino = root if lock_at_root else root / "src-tauri"
        destino.mkdir(parents=True, exist_ok=True)
        (destino / "Cargo.lock").write_text(bloques)
    if node_modules is not None:
        for nombre, version in node_modules.items():
            pkg = root / "node_modules" / "@tauri-apps" / nombre
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "package.json").write_text(json.dumps({"version": version}))
    if bun_lock is not None:
        lineas = "".join(
            f'      "@tauri-apps/{k}@{v}",\n' for k, v in bun_lock.items()
        )
        (root / "bun.lock").write_text("{\n" + lineas + "}\n")


class CasaYNoCasa(unittest.TestCase):
    """Los dos casos de fondo: alineado pasa, desalineado corta."""

    def test_alineado_pasa(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5", "plugin-fs": "^2.7.0"},
                crates={"tauri": "2.12.7", "tauri-plugin-fs": "2.7.1"},
                node_modules={"api": "2.12.5", "plugin-fs": "2.7.1"},
            )
            desalineados, saltear = guard.check(tmp)
            self.assertIsNone(saltear)
            self.assertEqual(desalineados, [])
            self.assertEqual(guard.main(["--repo-dir", tmp]), 0)

    def test_minor_distinta_corta(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5", "plugin-dialog": "^2.9.0"},
                crates={"tauri": "2.12.7", "tauri-plugin-dialog": "2.8.4"},
                node_modules={"api": "2.12.5", "plugin-dialog": "2.9.0"},
            )
            desalineados, saltear = guard.check(tmp)
            self.assertIsNone(saltear)
            self.assertEqual(
                desalineados,
                [("tauri-plugin-dialog", "2.8.4", "@tauri-apps/plugin-dialog", "2.9.0")],
            )
            self.assertEqual(guard.main(["--repo-dir", tmp]), 1)


class QueParesCompara(unittest.TestCase):
    """Que apare lo que el CLI apara, y nada más."""

    def test_api_contra_crate_tauri(self):
        # @tauri-apps/api se compara contra el crate `tauri`, no contra otro.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.11.0"},
                crates={"tauri": "2.12.7"},
                node_modules={"api": "2.11.0"},
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(
                desalineados, [("tauri", "2.12.7", "@tauri-apps/api", "2.11.0")]
            )

    def test_cli_no_se_compara(self):
        # @tauri-apps/cli no tiene crate asociado: aunque su minor difiera del
        # crate `tauri`, no es un desalineo que tauri build mire.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5", "cli": "~2.11.0"},
                crates={"tauri": "2.12.7"},
                node_modules={"api": "2.12.5", "cli": "2.11.0"},
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(desalineados, [])

    def test_par_con_una_sola_mitad_se_saltea(self):
        # Plugin en npm pero sin su crate en el candado (o al revés): el CLI no
        # compara ese par, y el guardia tampoco.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5", "plugin-shell": "^2.6.0"},
                crates={"tauri": "2.12.7"},  # sin tauri-plugin-shell
                node_modules={"api": "2.12.5", "plugin-shell": "2.9.0"},
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(desalineados, [])

    def test_patch_distinta_no_corta(self):
        # Difiere sólo el patch: misma minor, el CLI no corta.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.0"},
                crates={"tauri": "2.12.7"},
                node_modules={"api": "2.12.0"},
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(desalineados, [])


class DeDondeLee(unittest.TestCase):
    """Las fuentes de cada versión."""

    def test_node_modules_le_gana_al_bun_lock(self):
        # node_modules es lo instalado; si difiere del bun.lock, manda el primero.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"plugin-fs": "^2.8.0"},
                crates={"tauri-plugin-fs": "2.8.1"},
                node_modules={"plugin-fs": "2.8.0"},  # casa con el crate (2.8)
                bun_lock={"plugin-fs": "2.7.0"},       # desalineado, pero no se usa
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(desalineados, [])

    def test_cae_al_bun_lock_sin_node_modules(self):
        # Sin node_modules (corrida local sin instalar), lee el bun.lock.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"plugin-dialog": "^2.9.0"},
                crates={"tauri-plugin-dialog": "2.8.4"},
                bun_lock={"plugin-dialog": "2.9.0"},
            )
            desalineados, _ = guard.check(tmp)
            self.assertEqual(
                desalineados,
                [("tauri-plugin-dialog", "2.8.4", "@tauri-apps/plugin-dialog", "2.9.0")],
            )

    def test_candado_en_la_raiz_del_workspace(self):
        # Un miembro de workspace no lleva su Cargo.lock: está en la raíz.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"plugin-dialog": "^2.9.0"},
                crates={"tauri-plugin-dialog": "2.8.4"},
                node_modules={"plugin-dialog": "2.9.0"},
                lock_at_root=True,
            )
            desalineados, saltear = guard.check(tmp)
            self.assertIsNone(saltear)
            self.assertEqual(len(desalineados), 1)


class NoEsAplicacionTauri(unittest.TestCase):
    """Fuera de una aplicación Tauri, el guardia se calla y pasa."""

    def test_sin_package_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(tmp, crates={"tauri": "2.12.7"})
            desalineados, saltear = guard.check(tmp)
            self.assertEqual(desalineados, [])
            self.assertIsNotNone(saltear)
            self.assertEqual(guard.main(["--repo-dir", tmp]), 0)

    def test_sin_src_tauri(self):
        # Una biblioteca o un plugin: tiene @tauri-apps pero no compila con tauri build.
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5"},
                node_modules={"api": "2.12.5"},
                with_src_tauri=False,
            )
            desalineados, saltear = guard.check(tmp)
            self.assertEqual(desalineados, [])
            self.assertIsNotNone(saltear)

    def test_sin_dependencias_tauri(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(tmp, package_deps={}, crates={"tauri": "2.12.7"})
            desalineados, saltear = guard.check(tmp)
            self.assertEqual(desalineados, [])
            self.assertIsNotNone(saltear)

    def test_sin_cargo_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            build_repo(
                tmp,
                package_deps={"api": "~2.12.5"},
                node_modules={"api": "2.12.5"},
            )
            desalineados, saltear = guard.check(tmp)
            self.assertEqual(desalineados, [])
            self.assertIsNotNone(saltear)


if __name__ == "__main__":
    unittest.main()
