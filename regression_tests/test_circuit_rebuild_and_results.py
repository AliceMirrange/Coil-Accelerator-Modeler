"""Rebuild native Circuit names and verify imported Results current probes."""

from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock

from maxwell_circuit_toolkit import core


class NativeDesign:
    def __init__(self, project, name, kind="Maxwell Circuit"):
        self.project, self.name, self.kind = project, name, kind

    def GetName(self):
        return "12;" + self.name

    def GetDesignType(self):
        return self.kind

    def RenameDesignInstance(self, old, new):
        assert self.name == old
        self.name = new


class NativeProject:
    def __init__(self):
        self.designs = [NativeDesign(self, "LV10")]
        self.reserved = set()
        self.active = None

    def GetDesigns(self):
        return self.designs[:]

    def SetActiveDesign(self, name):
        self.active = name

    def DeleteDesign(self, name):
        self.reserved.add(name)
        self.designs = [design for design in self.designs if design.name != name]

    def create(self, *, circuit_design):
        if circuit_design in self.reserved or any(d.name == circuit_design for d in self.designs):
            raise RuntimeError("Design already exists")
        design = NativeDesign(self, circuit_design)
        self.designs.append(design)
        return design


class CircuitRebuildTests(unittest.TestCase):
    def test_repeated_rebuild_does_not_reuse_native_deleted_name(self):
        project = NativeProject()
        app = NS(oproject=project, design_name="PC_LV10", create_external_circuit=project.create)
        for _ in range(2):
            result = core.create_external_circuit_design(app, "LV10")
            self.assertEqual(result.name, "LV10")
            self.assertEqual([d.name for d in project.designs], ["LV10"])
        self.assertNotIn("LV10", project.reserved)

    def test_creation_failure_restores_original_design_name(self):
        project = NativeProject()
        app = NS(oproject=project, design_name="PC_LV10",
                 create_external_circuit=Mock(side_effect=RuntimeError("failed")))
        with self.assertRaisesRegex(RuntimeError, "failed"):
            core.create_external_circuit_design(app, "LV10")
        self.assertEqual([d.name for d in project.designs], ["LV10"])

    def test_replacement_disabled_does_not_modify_design(self):
        project = NativeProject()
        app = NS(oproject=project, design_name="PC_LV10", create_external_circuit=Mock())
        with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "already exists"):
            core.create_external_circuit_design(app, "LV10", delete_existing=False)
        app.create_external_circuit.assert_not_called()
        self.assertEqual([d.name for d in project.designs], ["LV10"])

    def test_cannot_replace_maxwell_model_with_circuit(self):
        project = NativeProject()
        project.designs[0].kind = "Maxwell 2D"
        app = NS(oproject=project, design_name="PC_LV10", create_external_circuit=Mock())
        with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "not a Maxwell Circuit"):
            core.create_external_circuit_design(app, "LV10")
        self.assertEqual(project.designs[0].name, "LV10")


class ImportedCurrentResultsTests(unittest.TestCase):
    def probe_file(self, path):
        path.write_text(
            "VFw_1 0 n1 DC 0\n.PRINT TRAN PROBE VFw_1(t) I(VFw_1)\n"
            "VFw_2 0 n2 DC 0\n.PRINT TRAN PROBE VFw_2(t) I(VFw_2)\n"
        )

    def app(self, quantities):
        report = NS(GetAllQuantities=Mock(return_value=quantities))
        app = NS(nominal_adaptive="Setup1 : Transient", odesign=NS(GetModule=Mock(return_value=report)))
        return app, report

    def test_requires_all_ammeters_in_maxwell_results(self):
        app, report = self.app(["BranchCurrent(VFw_1)", "BranchCurrent(VFw_2)"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            self.probe_file(path)
            expected = core.verify_external_circuit_branch_currents(app, path)
        self.assertEqual(expected, ["BranchCurrent(VFw_1)", "BranchCurrent(VFw_2)"])
        app.odesign.GetModule.assert_called_once_with("ReportSetup")
        report.GetAllQuantities.assert_called_once_with(
            "Transient", "Rectangular Plot", "Setup1 : Transient", "", "BranchCurrent")

    def test_missing_current_probe_fails_even_when_import_returned_true(self):
        app, _ = self.app(["BranchCurrent(VFw_1)"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            self.probe_file(path)
            with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, r"BranchCurrent\(VFw_2\)"):
                core.verify_external_circuit_branch_currents(app, path)

    def test_without_analysis_setup_cannot_claim_current_probe_verified(self):
        app, _ = self.app([])
        app.nominal_adaptive = None
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            self.probe_file(path)
            with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "no transient analysis setup"):
                core.verify_external_circuit_branch_currents(app, path)

    def test_expected_probe_missing_from_export_is_not_silently_skipped(self):
        app, _ = self.app([])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "circuit.sph"
            path.write_text("R1 a 0 1\n")
            with self.assertRaisesRegex(core.MaxwellCircuitToolkitError, "VFw_1"):
                core.verify_external_circuit_branch_currents(app, path, expected_sources=["VFw_1"])


if __name__ == "__main__":
    unittest.main()
