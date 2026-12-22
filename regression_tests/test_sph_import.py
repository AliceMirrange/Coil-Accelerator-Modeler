"""Prevent long unused project expressions and false-positive AEDT imports."""

from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock

from maxwell_circuit_toolkit import core


class SphPreparationTests(unittest.TestCase):
    def test_preserves_circuit_and_transitive_dependencies_only(self):
        body = "R1 a b '$coil_R_1'\r\nC1 b 0 '$C_1'\r\n.end\r\n"
        data = (
            ".PARAM $C_1=0.001\r\n.PARAM $rho=1\r\n.PARAM $turns=2\r\n"
            ".EXPRESSION $coil_R_1='$rho*$turns^2'\r\n"
            ".EXPRESSION $mass_coil='" + "$unused+" * 100 + "1'\r\n"
            ".PARAM $unused=9\r\n*begin toplevel circuit\r\n" + body
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            path.write_bytes(data.encode())
            self.assertEqual(core.prepare_external_circuit_netlist(path), ["$mass_coil", "$unused"])
            result = path.read_bytes().decode()
            self.assertTrue(result.endswith(body))
            self.assertIn(".PARAM $rho=1\r\n", result)
            self.assertIn(".PARAM $turns=2\r\n", result)
            self.assertIn(".EXPRESSION $coil_R_1='$rho*$turns^2'", result)
            self.assertEqual(core.prepare_external_circuit_netlist(path), [])

    def test_keeps_case_insensitive_references_and_continuations(self):
        data = (
            ".PARAM $R=1\n.PARAM $C=2\n"
            ".EXPRESSION $combined='$r\n+ +$c'\n"
            ".EXPRESSION $unused='1\n+ +2'\n"
            "R1 a 0 '$COMBINED'\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            path.write_text(data)
            self.assertEqual(core.prepare_external_circuit_netlist(path), ["$unused"])
            self.assertIn("+ +$c'", path.read_text())
            self.assertNotIn("+ +2'", path.read_text())

    def test_rejects_used_overlong_expression_without_changing_file(self):
        data = ".EXPRESSION $required='" + "1+" * 260 + "1'\nR1 a 0 '$required'\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            path.write_text(data)
            with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, r"\$required"):
                core.prepare_external_circuit_netlist(path)
            self.assertEqual(path.read_text(), data)

    def test_external_library_keeps_potentially_used_globals(self):
        data = '.PARAM $library_parameter=2\n.INCLUDE "external.sph"\nR1 a 0 1\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            path.write_text(data)
            self.assertEqual(core.prepare_external_circuit_netlist(path), [])
            self.assertEqual(path.read_text(), data)


class NativeImportStatusTests(unittest.TestCase):
    def app(self, messages):
        return NS(
            project_name="example",
            odesktop=NS(GetMessages=Mock(side_effect=messages)),
            edit_external_circuit=Mock(return_value=True),
        )

    def test_native_error_overrides_pyaedt_true_result(self):
        app = self.app([[], ["Error encountered in importing file: unsupported device"]])
        with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "unsupported device"):
            core._edit_external_circuit_checked(app, netlist_file_path="circuit.sph")

    def test_existing_errors_do_not_fail_new_successful_import(self):
        app = self.app([["old solver error"], ["old solver error"]])
        core._edit_external_circuit_checked(app, netlist_file_path="circuit.sph")
        app.edit_external_circuit.assert_called_once_with(netlist_file_path="circuit.sph")

    def test_repeated_identical_error_is_still_new(self):
        app = self.app([["import failed"], ["import failed", "import failed"]])
        with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "import failed"):
            core._edit_external_circuit_checked(app, netlist_file_path="circuit.sph")

    def test_export_is_prepared_before_native_import(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"

            def export(output_file):
                Path(output_file).write_text(
                    ".PARAM $R=1\n.EXPRESSION $mass='" + "1+" * 300 + "1'\nR1 a 0 '$R'\n"
                )
                return True

            def import_netlist(**kwargs):
                self.assertNotIn("$mass", Path(kwargs["netlist_file_path"]).read_text())
                return True

            app = self.app([[], []])
            app.edit_external_circuit.side_effect = import_netlist
            core.export_and_assign_external_circuit(
                app, NS(export_netlist_from_schematic=export),
                circuit_design="example", netlist_path=path,
            )


if __name__ == "__main__":
    unittest.main()
