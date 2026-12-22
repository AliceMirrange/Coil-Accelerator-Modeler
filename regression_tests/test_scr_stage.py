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
                "VPWL": "Type T1 T2 T3 T4 V1 V2 V3 V4",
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
    def build(self, topology=core.TOPOLOGY_FILM_CAPACITOR_SCR, count=2, **options):
        opt = core.AcceleratorCircuitOptions(topology=topology, **options)
        self.sheet = Schematic()
        circuit = NS(modeler=NS(schematic=self.sheet))
        indices = list(range(1, count+1))
        coils = [NS(name=f"L_{i}") for i in indices]
        with (
            patch.object(core, "rotate_ccw_once"),
            patch.object(core, "rotate_ccw_three_times"),
            patch.object(core, "_wire_endpoint_xy", self.sheet.endpoint),
        ):
            place = (core._place_thin_film_scr_topology if topology == core.TOPOLOGY_FILM_CAPACITOR_SCR
                     else core._place_boost_topology)
            return place(circuit, coils, indices, opt, None)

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
                        ("C_film", "n2"), ("SW", "n4"), ("VPULSE", "n2"),
                        ("Timer", "n2"), ("GateSwitch", "n4"), ("Pickup", "n4")))
                    nets = [
                        f"C_film_{i}.n1 L_{i}.n1",
                        f"L_{i}.n2 DIODE_{i}.n1",
                        f"DIODE_{i}.n2 SW_{i}.n1",
                        f"SW_{i}.n2 SW_{i}.n3 Pickup_{i}.n2",
                        f"VPULSE_{i}.n1 C_Timer_{i}.n1 GateSwitch_{i}.n1 Pickup_{i}.n1",
                        f"C_Timer_{i}.n2 GateSwitch_{i}.n3 Timer_{i}.n1",
                        f"GateSwitch_{i}.n2 Gate_{i}.n1",
                        f"Gate_{i}.n2 VGate_{i}.n1",
                        f"VGate_{i}.n2 Pickup_{i}.n3",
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
        self.assertEqual((model.parameters["Ion"], model.parameters["Ioff"]), ("1.1*$Ihold", "$Ihold"))
        parts = self.sheet.parts
        pickup = parts["ScrPickup"]
        self.assertEqual(pickup.kind, "SW_IModel")
        self.assertEqual((pickup.parameters["Ion"], pickup.parameters["Ioff"]), ("0.5A", "0.49A"))
        self.assertEqual((pickup.parameters["Ron"], pickup.parameters["Roff"]), ("0.6*$V/$Ihold", "1e9ohm"))
        timer = parts["ScrGateTimer"].parameters
        self.assertEqual((timer["Von"], timer["Ron"]), ("0.8*$V", "0.001ohm"))
        self.assertAlmostEqual(float(timer["Voff"].removesuffix("*$V")), 1.2 / math.e)
        for i, sw in enumerate(result.switches, 1):
            self.assertEqual((sw.kind, sw.parameters["MOD"]), ("SW_I4", model.parameters["DeviceName"]))
            detector = parts[f"Pickup_{i}"]
            self.assertEqual((detector.kind, detector.parameters["MOD"]), ("SW_I4", pickup.parameters["DeviceName"]))
            gate = parts[f"GateSwitch_{i}"]
            self.assertEqual((gate.kind, gate.parameters["MOD"]), ("SW_V4", timer["DeviceName"]))
            self.assertEqual(parts[f"C_Timer_{i}"].parameters, {"C": "82.5nF", "IC": "0V"})
            self.assertEqual(parts[f"Timer_{i}"].parameters["R"], "1000ohm")
            self.assertEqual(parts[f"Gate_{i}"].parameters["R"], "2*$V-0.001")
            self.assertEqual(parts[f"C_film_{i}"].parameters, {"C": f"$C_{i}", "IC": "$V"})

    def test_position_compensation_excludes_first_stage(self):
        for mode in ("absolute", "normalized"):
            with self.subTest(mode=mode):
                result = self.build(initial_position_mode=mode, projectile_initial_z_variable="offset")
                pulses = [p.parameters for p in result.pulses]
                self.assertEqual([p["Td"] for p in pulses], ["$POSon_1", "$POSon_2-$offset"])
                for pulse in pulses:
                    self.assertEqual((pulse["Type"], pulse["V1"], pulse["V2"]), ("POS", "0V", "1.2*$V"))

    def test_boost_scr_substitution_preserves_the_transfer_path(self):
        for topology, stride in ((core.TOPOLOGY_SINGLE_BOOST, 1), (core.TOPOLOGY_ODD_EVEN_BOOST, 2)):
            for scr in (False, True):
                with self.subTest(topology=topology, scr=scr):
                    result = self.build(topology, 5, boost_use_scr=scr, scr_freewheel=False)
                    self.assertEqual(len(result.freewheel_current_probes), 5)
                    self.assertEqual(len(result.return_resistors), stride)
                    self.assertEqual(len(result.gate_current_probes), 5 if scr else 0)
                    self.assertEqual(len(result.scr_blocking_diodes), 5 if scr else 0)
                    self.assertEqual(len(result.pulse_shunt_resistors), 0 if scr else 5)
                    self.assertEqual(len(result.vpwl_sources), 0 if scr else 1)
                    for i, switch in enumerate(result.switches, 1):
                        self.assertEqual(switch.kind, "SW_I4" if scr else "SW_V4")
                        branch = f"D_SCR_{i}" if scr else f"SW_{i}"
                        self.assertIn({f"R_coil_{i}.n2", f"DIODE_{i}.n1", branch+".n1"}, self.sheet.nets)
                        if scr:
                            self.assertIn({f"D_SCR_{i}.n2", f"SW_{i}.n1"}, self.sheet.nets)
                            self.assertIn({f"SW_{i}.n2", f"SW_{i}.n3", f"Pickup_{i}.n2"}, self.sheet.nets)
                            self.assertIn({f"VGate_{i}.n2", f"Pickup_{i}.n3"}, self.sheet.nets)
                            self.assertEqual(self.sheet.parts[f"Pickup_{i}"].parameters["MOD"], "ScrPickup")
                        if i+stride <= 5:
                            node = next(net for net in self.sheet.nets if f"DIODE_{i}.n2" in net)
                            self.assertIn(f"L_{i+stride}.n1", node)
                            self.assertIn(f"C_storage_{i+stride}.n1", node)

    def test_custom_supply_variable(self):
        result = self.build(initial_voltage_variable="Vbank")
        self.assertEqual(result.pulses[0].parameters["V2"], "1.2*$Vbank")
        self.assertEqual(self.sheet.parts["Gate_2"].parameters["R"], "2*$Vbank-0.001")
        self.assertEqual(self.sheet.parts["ScrGateTimer"].parameters["Von"], "0.8*$Vbank")
        self.assertEqual(self.sheet.parts["ScrPickup"].parameters["Ron"], "0.6*$Vbank/$Ihold")

    def test_boost_default_uses_position_switch_and_scaled_voltage(self):
        for topology in (core.TOPOLOGY_SINGLE_BOOST, core.TOPOLOGY_ODD_EVEN_BOOST):
            with self.subTest(topology=topology):
                result = self.build(topology)
                self.assertTrue(all(part.kind == "SW_V4" for part in result.switches))
                first, second = result.pulses
                self.assertEqual((first.kind, second.kind), ("VPWL", "VPulse"))
                self.assertEqual(first.parameters["V1"], "1.2*$V")
                self.assertEqual(first.parameters["V2"], "1.2*$V")
                self.assertEqual(second.parameters["V2"], "1.2*$V")
                self.assertNotIn("ScrPickup", self.sheet.parts)

    def test_missing_hold_current_creates_default_in_amperes(self):
        opt = core.AcceleratorCircuitOptions(topology=core.TOPOLOGY_FILM_CAPACITOR_SCR)
        app = NS(oproject=NS(GetVariables=lambda: []),
                 variable_manager=NS(variables={"$Ihold": NS(units="A", si_value=1.5)}))
        with patch.object(core, "set_global_variables_low_level") as create:
            created = core._prepare_scr_variables(app, opt)
        self.assertEqual(created, {"$Ihold": "1.5A"})
        create.assert_called_once_with(app, created, overwrite_existing=False, verify=True)

    def test_existing_hold_current_keeps_expression_and_case(self):
        opt = core.AcceleratorCircuitOptions(boost_use_scr=True, scr_hold_current="2A")
        for name in ("$Ihold", "$IHOLD"):
            with self.subTest(name=name):
                existing = NS(units="mA", si_value=0.25, expression="$Iref/4")
                app = NS(oproject=NS(GetVariables=lambda: [name]),
                         variable_manager=NS(variables={name: existing}))
                with patch.object(core, "set_global_variables_low_level") as write:
                    self.assertEqual(core._prepare_scr_variables(app, opt), {})
                write.assert_not_called()
                self.assertEqual(existing.expression, "$Iref/4")

    def test_invalid_width_rejected_before_project_changes(self):
        for width in (0, -1, math.nan, math.inf):
            with self.subTest(width=width), self.assertRaisesRegex(ValueError, "SCR"):
                opt = core.AcceleratorCircuitOptions(
                    topology=core.TOPOLOGY_FILM_CAPACITOR_SCR, scr_gate_width_us=width)
                core.build_accelerator_external_circuit(None, options=opt)


if __name__ == "__main__":
    unittest.main()
