#!/usr/bin/env python3
"""Pruebas de `deb_depends_check.py`.

El guardia compara las dependencias `.deb` declaradas contra lo que el binario
enlaza. Lo que importa es que **corte donde el `.deb` quedaría roto** (un `.so`
enlazado sin su paquete declarado) y que **sólo avise** donde sobra algo, sin
inventar faltas ni sobras que no existen.

Nada acá toca `readelf`, `dpkg` ni `ldconfig`: la comparación es pura y el resto
del I/O se mockea, porque el CI de este repo corre sin binarios reales.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import deb_depends_check as check


class CompareDepends(unittest.TestCase):
    """La lógica pura: faltas, sobras, coincidencia y sonames sin paquete."""

    def test_un_soname_enlazado_sin_paquete_declarado_es_falta(self):
        resultado = check.compare_depends(
            declared={"libgtk-3-0t64"},
            needed_sonames=["libgtk-3.so.0", "libwebkit2gtk-4.1.so.0"],
            soname_to_package={
                "libgtk-3.so.0": "libgtk-3-0t64",
                "libwebkit2gtk-4.1.so.0": "libwebkit2gtk-4.1-0",
            },
        )
        self.assertEqual(resultado.missing, ["libwebkit2gtk-4.1-0"])
        self.assertEqual(resultado.extra, [])

    def test_un_paquete_declarado_que_no_se_enlaza_es_sobra(self):
        resultado = check.compare_depends(
            declared={"libgtk-3-0t64", "libsoup2.4-1"},
            needed_sonames=["libgtk-3.so.0"],
            soname_to_package={"libgtk-3.so.0": "libgtk-3-0t64"},
        )
        self.assertEqual(resultado.extra, ["libsoup2.4-1"])
        self.assertEqual(resultado.missing, [])

    def test_declarado_igual_a_enlazado_no_marca_nada(self):
        resultado = check.compare_depends(
            declared={"libgtk-3-0t64", "libwebkit2gtk-4.1-0"},
            needed_sonames=["libgtk-3.so.0", "libwebkit2gtk-4.1.so.0"],
            soname_to_package={
                "libgtk-3.so.0": "libgtk-3-0t64",
                "libwebkit2gtk-4.1.so.0": "libwebkit2gtk-4.1-0",
            },
        )
        self.assertEqual(resultado.missing, [])
        self.assertEqual(resultado.extra, [])
        self.assertEqual(
            resultado.linked, ["libgtk-3-0t64", "libwebkit2gtk-4.1-0"]
        )

    def test_soname_sin_paquete_va_a_unmapped_y_no_es_falta(self):
        resultado = check.compare_depends(
            declared=set(),
            needed_sonames=["libraro.so.1", "libausente.so.2"],
            soname_to_package={"libraro.so.1": None},  # libausente: ni está
        )
        self.assertEqual(resultado.unmapped, ["libausente.so.2", "libraro.so.1"])
        self.assertEqual(resultado.missing, [])
        self.assertEqual(resultado.linked, [])

    def test_dos_sonames_del_mismo_paquete_cuentan_una_vez(self):
        resultado = check.compare_depends(
            declared={"libglib2.0-0t64"},
            needed_sonames=["libglib-2.0.so.0", "libgio-2.0.so.0"],
            soname_to_package={
                "libglib-2.0.so.0": "libglib2.0-0t64",
                "libgio-2.0.so.0": "libglib2.0-0t64",
            },
        )
        self.assertEqual(resultado.linked, ["libglib2.0-0t64"])
        self.assertEqual(resultado.missing, [])


def write_conf(directory, depends):
    ruta = os.path.join(directory, "tauri.conf.json")
    with open(ruta, "w", encoding="utf-8") as handle:
        json.dump({"bundle": {"linux": {"deb": {"depends": depends}}}}, handle)
    return ruta


def write_json(directory, name, content):
    ruta = os.path.join(directory, name)
    with open(ruta, "w", encoding="utf-8") as handle:
        json.dump(content, handle)
    return ruta


def deb_conf(depends):
    return {"bundle": {"linux": {"deb": {"depends": depends}}}}


class ParseDeclaredDepends(unittest.TestCase):
    """Normalización de `bundle.linux.deb.depends` a un conjunto de nombres."""

    def test_saca_version_arquitectura_y_abre_alternativas(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_conf(
                tmp,
                [
                    "libgtk-3-0t64",
                    "libssl3 (>= 3.0)",
                    "libsoup2.4-1 | libsoup-3.0-0",
                    "libfoo:any",
                ],
            )
            self.assertEqual(
                check.parse_declared_depends(ruta),
                {
                    "libgtk-3-0t64",
                    "libssl3",
                    "libsoup2.4-1",
                    "libsoup-3.0-0",
                    "libfoo",
                },
            )

    def test_sin_seccion_deb_devuelve_conjunto_vacio(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = os.path.join(tmp, "tauri.conf.json")
            with open(ruta, "w", encoding="utf-8") as handle:
                json.dump({"bundle": {}}, handle)
            self.assertEqual(check.parse_declared_depends(ruta), set())

    def test_depends_null_devuelve_conjunto_vacio_sin_explotar(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_json(
                tmp,
                "tauri.conf.json",
                {"bundle": {"linux": {"deb": {"depends": None}}}},
            )
            self.assertEqual(check.parse_declared_depends(ruta), set())

    def test_secciones_null_devuelven_conjunto_vacio_sin_explotar(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_json(tmp, "tauri.conf.json", {"bundle": {"linux": None}})
            self.assertEqual(check.parse_declared_depends(ruta), set())

    def test_la_config_de_linux_pisa_a_la_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_json(tmp, "tauri.conf.json", deb_conf(["libbase"]))
            write_json(tmp, "tauri.linux.conf.json", deb_conf(["libonly-linux"]))
            self.assertEqual(check.parse_declared_depends(ruta), {"libonly-linux"})
            self.assertEqual(check.load_declared_depends(ruta), ["libonly-linux"])

    def test_config_de_linux_sin_depends_deja_ganar_a_la_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_json(tmp, "tauri.conf.json", deb_conf(["libbase"]))
            write_json(
                tmp,
                "tauri.linux.conf.json",
                {"bundle": {"linux": {"deb": {}}}},
            )
            self.assertEqual(check.parse_declared_depends(ruta), {"libbase"})

    def test_config_de_linux_con_depends_null_reemplaza_con_vacio(self):
        with tempfile.TemporaryDirectory() as tmp:
            ruta = write_json(tmp, "tauri.conf.json", deb_conf(["libbase"]))
            write_json(tmp, "tauri.linux.conf.json", deb_conf(None))
            self.assertEqual(check.parse_declared_depends(ruta), set())


class Run(unittest.TestCase):
    """La orquestación, con el I/O de sistema mockeado."""

    def run_con(self, declared, needed, soname_map, libs):
        """Corre `run()` con readelf/dpkg simulados; `libs` = paquetes de biblioteca."""
        with mock.patch.object(
            check, "parse_declared_depends", return_value=set(declared)
        ), mock.patch.object(
            check, "read_needed_sonames", return_value=list(needed)
        ), mock.patch.object(
            check, "map_sonames_to_packages", return_value=dict(soname_map)
        ), mock.patch.object(
            check,
            "package_owns_shared_library",
            side_effect=lambda paquete, **_: paquete in libs,
        ):
            return check.run("tauri.conf.json", "bin", "release")

    def test_la_base_del_sistema_no_cuenta_como_falta_ni_como_sobra(self):
        _, missing, extra_libs = self.run_con(
            declared={"libstdc++6"},
            needed=["libc.so.6", "libgcc_s.so.1"],
            soname_map={"libc.so.6": "libc6", "libgcc_s.so.1": "libgcc-s1"},
            libs={"libstdc++6", "libc6", "libgcc-s1"},
        )
        self.assertEqual(missing, [])
        self.assertEqual(extra_libs, [])

    def test_la_sobra_se_acota_a_paquetes_de_biblioteca(self):
        _, _, extra_libs = self.run_con(
            declared={"libsoup2.4-1", "xdg-utils", "hicolor-icon-theme"},
            needed=[],
            soname_map={},
            libs={"libsoup2.4-1"},
        )
        self.assertEqual(extra_libs, ["libsoup2.4-1"])

    def test_una_falta_real_sigue_saliendo_junto_a_la_base(self):
        _, missing, _ = self.run_con(
            declared=set(),
            needed=["libc.so.6", "libgtk-3.so.0"],
            soname_map={"libc.so.6": "libc6", "libgtk-3.so.0": "libgtk-3-0t64"},
            libs=set(),
        )
        self.assertEqual(missing, ["libgtk-3-0t64"])


class Main(unittest.TestCase):
    """El código de salida: la falta corta, `--solo-avisar` la baja a aviso."""

    def main_con(self, missing, extra_libs, argv):
        divergence = check.Divergence(
            missing=list(missing), extra=[], unmapped=[], linked=[]
        )
        with tempfile.TemporaryDirectory() as tmp:
            conf = write_conf(tmp, [])
            salida = io.StringIO()
            with mock.patch.object(
                check, "run", return_value=(divergence, missing, extra_libs)
            ), contextlib.redirect_stdout(salida):
                codigo = check.main(["--tauri-conf", conf, "--binary", "x"] + argv)
        return codigo, salida.getvalue()

    def test_una_falta_corta_con_codigo_uno(self):
        codigo, salida = self.main_con(["libgtk-3-0t64"], [], [])
        self.assertEqual(codigo, 1)
        self.assertIn("libgtk-3-0t64", salida)

    def test_solo_avisar_no_corta_aunque_falte_algo(self):
        codigo, salida = self.main_con(["libgtk-3-0t64"], [], ["--solo-avisar"])
        self.assertEqual(codigo, 0)
        self.assertIn("libgtk-3-0t64", salida)

    def test_una_sobra_sola_avisa_y_no_corta(self):
        codigo, salida = self.main_con([], ["libsoup2.4-1"], [])
        self.assertEqual(codigo, 0)
        self.assertIn("::warning::", salida)

    def test_sin_tauri_conf_no_hay_nada_que_comprobar(self):
        salida = io.StringIO()
        with contextlib.redirect_stdout(salida):
            codigo = check.main(["--tauri-conf", "/no/existe/tauri.conf.json"])
        self.assertEqual(codigo, 0)


if __name__ == "__main__":
    unittest.main()
