"""Reproduce the SW_I4 motion test with the Maxwell 2D transient solver.

Run from the repository root, for example:
    python tools/validate_scr_motion.py --version 2026.1
Each invocation creates a new directory and a dedicated, headless AEDT session.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from maxwell2d_toolkit.core import Maxwell2DToolkit
from maxwell_circuit_toolkit import (
    AcceleratorCircuitOptions,
    TOPOLOGY_FILM_CAPACITOR_SCR,
    TOPOLOGY_ODD_EVEN_BOOST,
    TOPOLOGY_SINGLE_BOOST,
    build_accelerator_external_circuit,
    mirror_external_circuit_project_variables,
)

# The drive scales with the supply while the pickup threshold stays fixed.
GATE_PULSE_A = 0.6
PICKUP_THRESHOLD_A = 0.5


def build_field(app, speed: float, stop_us: int = 550) -> None:
    model = Maxwell2DToolkit(app)
    model.set_model_units("mm")
    material = app.materials.add_material("MotionTestCore")
    material.permeability = 30
    material.conductivity = 0
    material.mass_density = 7800
    model.rectangle([0, 0, -10], [10, 4], name="Plunger", material="MotionTestCore")
    model.rectangle([0, 0, -14], [30, 5], name="Band", material="vacuum")
    mesh_objects = ["Band", "Plunger"]
    for i in (1, 2, 3):
        body = model.rectangle(
            [6, 0, -2 + (i - 1) * 12], [10, 5], name=f"Body_{i}", material="copper",
        )
        mesh_objects.append(body.name)
        coil = model.assign_coil(body, name=f"Coil_{i}", turns=80)
        winding = model.create_empty_winding(
            name=f"Winding_{i}", winding_type="External", is_solid=False, resistance="0.6ohm",
        )
        model.add_coils_to_winding(winding, coil)
    region = model.create_region(pad_value=200, assign_balloon=False)
    if not app.assign_vector_potential(region.edges, 0, "A0"):
        raise RuntimeError("Failed to assign outer boundary")
    if not app.assign_translate_motion(
        "Band", axis="Z", velocity=f"{speed}m_per_sec", mechanical_transient=True,
        mass="0.03kg", negative_limit="-1mm", positive_limit="12mm",
        periodic_translate=False, motion_name="MotionSetup1",
    ):
        raise RuntimeError("Failed to assign mechanical transient")
    if not app.mesh.assign_length_mesh(
        mesh_objects, inside_selection=True, maximum_length=1.5,
        maximum_elements=3500, name="MotionMesh",
    ):
        raise RuntimeError("Failed to mesh moving assembly")
    app.modeler.fit_all()
    model.create_transient_setup(stop_time=f"{stop_us}us", time_step="5us")


def extract(app, output: Path, freewheel: bool) -> dict[str, list[float]]:
    report = app.odesign.GetModule("ReportSetup")
    solution = "Setup1 : Transient"
    channels = {"z_m": "Moving1.Position", "v_mps": "Moving1.Speed", "force_N": "Moving1.Force_z"}
    plots = {"Travel": ["z_m"], "Speed": ["v_mps"], "Force": ["force_N"]}
    for i in (1, 2, 3):
        channels.update({
            f"iw{i}": f"Current(Winding_{i})", f"ig{i}": f"BranchCurrent(VGate_{i})",
            f"cap{i}": f"NodeVoltage(IVC_{i})", f"pos{i}": f"NodeVoltage(ICTRL_{i})",
        })
        plots[f"Gate {i}"] = [f"ig{i}"]
        plots[f"Winding {i}"] = [f"iw{i}"]
        plots[f"Capacitor {i}"] = [f"cap{i}"]
        if freewheel:
            channels[f"fw{i}"] = f"BranchCurrent(VFw_{i})"
            plots[f"Winding {i}"].append(f"fw{i}")
    dataset, = report.GetSolutionDataPerVariation(
        "Transient", solution, [], ["Time:=", ["All"]], list(channels.values()),
    )
    traces = {"t_us": [round(t * 1e6, 8) for t in dataset.GetSweepValues("Time", True)]}
    for key, expr in channels.items():
        traces[key] = list(dataset.GetRealDataValues(expr, True))
    with (output / f"{app.design_name}.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(traces)
        writer.writerows(zip(*traces.values(), strict=True))
    for title, keys in plots.items():
        report.CreateReport(
            title, "Transient", "Rectangular Plot", solution, [], ["Time:=", ["All"]],
            ["X Component:=", "Time", "Y Component:=", [channels[k] for k in keys]],
        )
    app.save_project()
    return traces


def check(
    data: dict[str, list[float]], width: float, freewheel: bool, *,
    bank_v: int = 100, boost: bool = False, stop_us: int = 550,
) -> None:
    times = data["t_us"]
    step_v = 1.2 * bank_v
    if times[-1] != stop_us or not all(math.isfinite(v) for trace in data.values() for v in trace):
        raise ValueError("Incomplete or non-finite solution")
    if max(data["z_m"]) >= 0.009 or max(map(abs, data["ig3"])) > 0.001 or max(map(abs, data["pos3"])) > 0.01:
        raise ValueError("The out-of-range stage must not receive a trigger")
    # The transfer and return diodes allow winding current in an ungated Boost stage.
    if not boost and max(map(abs, data["iw3"])) > 0.001:
        raise ValueError("The isolated third winding must remain blocked")
    if data["v_mps"][-1] <= data["v_mps"][0] or max(data["force_N"]) <= 0:
        raise ValueError("No mechanical response")
    for i in (1, 2):
        gate, coil, cap = (data[f"{k}{i}"] for k in ("ig", "iw", "cap"))
        position = data[f"pos{i}"]
        if abs(max(position) - step_v) > 0.01:
            raise ValueError(f"Unexpected position step in stage {i}")
        edge = next(n for n, v in enumerate(position) if v > step_v / 2)
        if i == 2 and (edge == 0 or not data["z_m"][edge-1] <= 0.0002 <= data["z_m"][edge]):
            raise ValueError("Stage 2 did not trigger at 0.2 mm")
        high = [n for n, a in enumerate(gate) if a > PICKUP_THRESHOLD_A]
        if not high or high[-1] + 1 >= len(times):
            raise ValueError(f"Missing or incomplete gate pulse in stage {i}")
        start, end = high[0], high[-1] + 1
        if high != list(range(start, end)) or not edge <= start <= edge + 2:
            raise ValueError(f"Unexpected gate edges in stage {i}")
        if abs(times[end] - times[start] - width) > 5 or abs(max(gate) - GATE_PULSE_A) > 0.001:
            raise ValueError(f"Unexpected gate pulse in stage {i}")
        if (not boost and max(map(abs, coil[:start]), default=0) > 0.001) or min(coil[end:end+3]) < 1.5:
            raise ValueError(f"Premature conduction or loss of hold in stage {i}")
        if freewheel:
            fw = data[f"fw{i}"]
            if not (-1.2 < cap[-1] < -0.7 and fw[-1] > 1):
                raise ValueError(f"Freewheeling failed in stage {i}")
            if not boost and abs(fw[-1] - coil[-1]) >= 0.02:
                raise ValueError(f"Unexpected film capacitor current in stage {i}")
        elif min(cap) >= -10 or abs(coil[-1]) > 0.001:
            raise ValueError(f"Expected reverse voltage followed by turn-off in stage {i}")
        print(f"Stage {i} gate {times[start]:g}..{times[end]:g} us, "
              f"withdrawal {coil[end]:.3f} A, minimum capacitor voltage {min(cap):.3f} V")


def main() -> None:
    from ansys.aedt.core import Maxwell2d

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=None)
    parser.add_argument("--output", type=Path, default=ROOT / "tools" / "temp_tools")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--off", action="store_true", help="Omit the film capacitor freewheel branch")
    mode.add_argument("--boost", choices=["single", "odd-even"], help="Exercise a Boost SCR chain")
    parser.add_argument("--bank-v", type=int, choices=[100, 390], default=100)
    parser.add_argument("--fast", action="store_true", help="Use 4 m/s instead of 2 m/s")
    parser.add_argument("--width-us", type=int, choices=[60, 100], default=60)
    args = parser.parse_args()
    output = args.output.resolve() / datetime.now().strftime("SCR_%Y%m%d_%H%M%S_%f")
    output.mkdir(parents=True)
    print(output)
    name = "FreewheelOff" if args.off else "FreewheelOn"
    topology = TOPOLOGY_FILM_CAPACITOR_SCR
    if args.boost:
        name = "SingleBoost" if args.boost == "single" else "OddEvenBoost"
        topology = TOPOLOGY_SINGLE_BOOST if args.boost == "single" else TOPOLOGY_ODD_EVEN_BOOST
    stop_us = 460 if args.boost else 550
    app = Maxwell2d(
        project=str(output / (name + ".aedt")), design=name, solution_type="TransientZ",
        version=args.version, new_desktop=True, non_graphical=True, close_on_exit=False,
    )
    try:
        build_field(app, 4 if args.fast else 2, stop_us)
        if args.boost:
            for i in (1, 2, 3):
                app[f"$coil_R_{i}"] = "0.4ohm"
        app["$POSon_2"] = "0.2mm"
        app["$POSon_3"] = "9mm"
        opts = AcceleratorCircuitOptions(
            topology=topology, boost_use_scr=bool(args.boost), fallback_capacitance="100uF",
            fallback_initial_voltage=f"{args.bank_v}V", scr_gate_width_us=args.width_us, scr_freewheel=not args.off,
        )
        result = build_accelerator_external_circuit(
            app, options=opts, netlist_path=output / (name + ".sph"),
        )
        mirror_external_circuit_project_variables(
            app, circuit_design=opts.circuit_design, netlist_path=result.netlist_path,
        )
        app.oproject.SetActiveDesign(name)
        app.save_project()
        if app.validate_simple(str(output / "validate.log")) != 1:
            raise RuntimeError("Maxwell validation failed")
        if not app.analyze_setup("Setup1", blocking=True):
            raise RuntimeError("Transient solution failed")
        check(extract(app, output, not args.off), args.width_us, not args.off,
              bank_v=args.bank_v, boost=bool(args.boost), stop_us=stop_us)
    finally:
        app.release_desktop(close_projects=True, close_desktop=True)


if __name__ == "__main__":
    main()
