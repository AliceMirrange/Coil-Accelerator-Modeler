"""Exercise the SCR builder and its native pin connections without AEDT."""

import math
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from maxwell_circuit_toolkit import core


class Schematic:
    """Give each terminal a unique coordinate and join the actual wire endpoints."""

    def __init__(self):
        self.parts = {}
        self.pins = {}
        self.nets = set()

    def create_component(self, name, component_name, **kwargs):
        keys = {"SW_IModel": "DeviceName Ron Roff Ion Ioff", "Ammeter": "Name",
                "DIODE_Model": "IS RS N EG XTI BV IBV TNOM"}
        # The gate resistor and its series ammeter have the same instance label.
        label = "V" + name if component_name == "Ammeter" else name
        params = dict.fromkeys(keys.get(component_name, "").split())
        part = NS(name=label, kind=component_name, parameters=params)
        self.parts[label] = part
        return part

    def create_gnd(self, **kwargs):
        return NS(name="GND", pins=[NS(name="ref")])

    def endpoint(self, circuit, part, pin):
        label = f"{part.name}.{pin}"
        return self.pins.setdefault(label, (len(self.pins), len(self.pins)))

    def create_wire(self, points):
        pins = {xy: name for name, xy in self.pins.items()}
        joined = {pins[tuple(points[0])], pins[tuple(points[-1])]}
        for net in list(self.nets):
            if joined & net:
                self.nets.remove(net)
                joined.update(net)
        self.nets.add(frozenset(joined))
        return True


class ScrStageTests(unittest.TestCase):
    def build(self, **options):
        opt = core.AcceleratorCircuitOptions(topology=core.TOPOLOGY_FILM_CAPACITOR_SCR, **options)
        self.sheet = Schematic()
        circuit = NS(modeler=NS(schematic=self.sheet))
        coils = [NS(name="L_1"), NS(name="L_2")]
        with (
            patch.object(core, "rotate_ccw_once"),
            patch.object(core, "rotate_ccw_three_times"),
            patch.object(core, "_wire_endpoint_xy", self.sheet.endpoint),
        ):
            return core._place_thin_film_scr_topology(circuit, coils, [1, 2], opt, None)

    def test_complete_stage_nets_with_and_without_freewheel(self):
        for enabled in (False, True):
            with self.subTest(freewheel=enabled):
                result = self.build(scr_freewheel=enabled)
                self.assertEqual(len(result.freewheel_diodes), 2 if enabled else 0)
                self.assertEqual(len(result.freewheel_current_probes), 2 if enabled else 0)
                probes = [p.parameters["Name"] for p in result.gate_current_probes]
                self.assertEqual(probes, ["Gate_1", "Gate_2"])
                expected = set()
                ground = {"GND.ref"}
                for i in (1, 2):
                    self.assertEqual(self.sheet.parts[f"C_Timer_{i}"].parameters["C"], "100nF")
                    self.assertEqual(f"D_Fw_{i}" in self.sheet.parts, enabled)
                    self.assertEqual(f"VFw_{i}" in self.sheet.parts, enabled)
                    ground.update(f"{s}_{i}.{p}" for s, p in (
                        ("C_film", "n2"), ("SW", "n4"), ("VPULSE", "n2"), ("Timer", "n2"), ("GateSwitch", "n4")))
                    nets = [
                        f"C_film_{i}.n1 L_{i}.n1",
                        f"L_{i}.n2 DIODE_{i}.n1",
                        f"DIODE_{i}.n2 SW_{i}.n1",
                        f"SW_{i}.n2 SW_{i}.n3 VGate_{i}.n2",
                        f"VPULSE_{i}.n1 C_Timer_{i}.n1 GateSwitch_{i}.n1",
                        f"C_Timer_{i}.n2 GateSwitch_{i}.n3 Timer_{i}.n1",
                        f"GateSwitch_{i}.n2 Gate_{i}.n1",
                        f"Gate_{i}.n2 VGate_{i}.n1",
                    ]
                    if enabled:
                        ground.add(f"VFw_{i}.n1")
                        nets[0] += f" D_Fw_{i}.n2"
                        nets.append(f"D_Fw_{i}.n1 VFw_{i}.n2")
                    expected.update(frozenset(net.split()) for net in nets)
                self.assertEqual(self.sheet.nets, expected | {frozenset(ground)})

    def test_latch_and_gate_timer(self):
        result = self.build(scr_gate_width_us=82.5)
        model = result.switch_model
        self.assertEqual(model.kind, "SW_IModel")
        self.assertEqual((model.parameters["Ion"], model.parameters["Ioff"]), ("20A", "0.1A"))
        parts = self.sheet.parts
        timer = parts["ScrGateTimer"].parameters
        self.assertEqual((timer["Von"], timer["Ron"]), ("20V", "0.001ohm"))
        self.assertAlmostEqual(float(timer["Voff"].removesuffix("V")), 30 / math.e)
        for i, sw in enumerate(result.switches, 1):
            self.assertEqual((sw.kind, sw.parameters["MOD"]), ("SW_I4", model.parameters["DeviceName"]))
            gate = parts[f"GateSwitch_{i}"]
            self.assertEqual((gate.kind, gate.parameters["MOD"]), ("SW_V4", timer["DeviceName"]))
            self.assertEqual(parts[f"C_Timer_{i}"].parameters, {"C": "82.5nF", "IC": "0V"})
            self.assertEqual(parts[f"Timer_{i}"].parameters["R"], "1000ohm")
            self.assertEqual(parts[f"Gate_{i}"].parameters["R"], "0.999ohm")
            self.assertEqual(parts[f"C_film_{i}"].parameters, {"C": f"$C_{i}", "IC": "$V"})

    def test_position_compensation_excludes_first_stage(self):
        for mode in ("absolute", "normalized"):
            with self.subTest(mode=mode):
                result = self.build(initial_position_mode=mode, projectile_initial_z_variable="offset")
                pulses = [p.parameters for p in result.pulses]
                self.assertEqual([p["Td"] for p in pulses], ["$POSon_1", "$POSon_2-$offset"])
                for pulse in pulses:
                    self.assertEqual((pulse["Type"], pulse["V1"], pulse["V2"]), ("POS", "0V", "30V"))

    def test_invalid_width_rejected_before_project_changes(self):
        for width in (0, -1, math.nan, math.inf):
            with self.subTest(width=width), self.assertRaisesRegex(ValueError, "SCR"):
                opt = core.AcceleratorCircuitOptions(
                    topology=core.TOPOLOGY_FILM_CAPACITOR_SCR, scr_gate_width_us=width)
                core.build_accelerator_external_circuit(None, options=opt)


if __name__ == "__main__":
    unittest.main()
