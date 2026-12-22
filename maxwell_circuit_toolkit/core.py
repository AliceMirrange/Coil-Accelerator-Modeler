"""Maxwell Circuit helpers for external-circuit construction.

The functions in this module follow the AEDT/PyAEDT external-circuit workflow:

1. Start from a Maxwell 2D/3D transient design whose windings are ``External``.
2. ``Maxwell2d.create_external_circuit()`` creates a Maxwell Circuit design and
   places all External windings on the schematic.
3. Add Maxwell Circuit Elements with the public schematic API.
4. Export the circuit as an ``.sph`` netlist.
5. ``Maxwell2d.edit_external_circuit()`` assigns that netlist back to Maxwell.

Boost stages use position-controlled SW_V4 elements. Film-capacitor SCR
stages use SW_I4 with anode-current feedback and a timed gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import math
import re

from maxwell2d_toolkit.si import (
    normalize_aedt_scalar,
    refresh_aedt_variable_manager,
    verify_aedt_supported_real_variables,
)
from maxwell2d_toolkit.initial_position import (
    INITIAL_POSITION_ABSOLUTE,
    INITIAL_POSITION_NORMALIZED,
    PROJECTILE_INITIAL_Z_VARIABLE,
    PROJECTILE_INITIAL_Z_DEFAULT,
    initial_position_expression,
    initial_position_updates,
    projectile_move_vector,
    projectile_move_reminder,
    validate_normalized_initial_position,
)

Scalar = int | float | str
Progress = Callable[[str], None] | None

_DEFAULT_PREFIXES = {
    "length": "coil_Len",
    "z_start": "z_start",
    "pos_on": "POSon",
    "pos_dur": "POSdur",
    "r_dc": "coil_R",
    "capacitance": "C",
    "esr": "ESR",
    "initial_voltage": "V",
    "last_resistance": "Rlast",
}
_DEFAULT_SWITCH = {
    "model_name": "SW_Model_Common",
    "Ron": "0.001ohm",
    "Roff": "1000000ohm",
    "Von": "0.9*$V",
    "Voff": "0.1*$V",
}
_DEFAULT_PULSE = {
    "V1": "0V",
    "V2": "1.25*$V",
    "Tr": "0",
    "Tf": "0",
    "Period": "1e9mm",
    "shunt_resistance": "10000ohm",
}
_DEFAULT_PWL = {
    "fall_delta": "0.01mm",
    "end_position": "1e9mm",
}
_DEFAULT_INITIAL = {
    "pos_on": "0mm",
    "pos_dur": "10mm",
    "capacitance": "220uF",
    "initial_voltage": "390V",
    "esr": "400mOhm",
    "last_resistance": "1ohm",
}
_DEFAULT_DIODE = {"model_name": "DIODE_Model_Common"}
_DEFAULT_DIODE_PARAMETERS = {
    "IS": "1e-14A",
    "RS": "0ohm",
    "N": "1",
    "EG": "1.11V",
    "XTI": "3",
    "BV": "1e+30V",
    "IBV": "0.001A",
    "TNOM": "27",
}

TOPOLOGY_SINGLE_BOOST = "single_boost"
TOPOLOGY_ODD_EVEN_BOOST = "odd_even_boost"
TOPOLOGY_FILM_CAPACITOR_SCR = "film_capacitor_scr"
SCR_GATE_WIDTH_US = 100.0
PROJECTILE_MOVE_VECTOR = projectile_move_vector()
PROJECTILE_MOVE_REMINDER = projectile_move_reminder()
TOPOLOGY_DEFINITIONS: dict[str, str] = {
    TOPOLOGY_SINGLE_BOOST: "单路Boost",
    TOPOLOGY_ODD_EVEN_BOOST: "奇偶Boost",
    TOPOLOGY_FILM_CAPACITOR_SCR: "薄膜电容+模拟SCR (SW_I4)",
}


def available_topologies() -> list[tuple[str, str]]:
    """Return ``[(key, display_name), ...]`` in GUI display order."""
    return list(TOPOLOGY_DEFINITIONS.items())


def topology_display_name(key: str) -> str:
    """Return the human-readable name for a topology key."""
    try:
        return TOPOLOGY_DEFINITIONS[str(key)]
    except KeyError as exc:
        raise ValueError(f"Unsupported circuit topology: {key!r}") from exc


class MaxwellCircuitToolkitError(RuntimeError):
    """Raised when a Maxwell Circuit operation cannot be completed."""


def resolve_maxwell2d_design(design_types: Mapping[str, str], requested: str) -> str:
    """Select an existing Maxwell 2D design without creating a new design.

    An explicit model name wins. A missing or mistyped name can be resolved
    only when the project has exactly one Maxwell 2D model.
    """
    candidates = [name for name, kind in design_types.items() if kind == "Maxwell 2D"]
    if requested in candidates:
        return requested
    if len(candidates) == 1:
        return candidates[0]
    if requested in design_types:
        description = f"“{requested}”的类型是 {design_types[requested]}，不是 Maxwell 2D。"
    elif requested:
        description = f"未找到 Maxwell2D Design“{requested}”。"
    else:
        description = "未指定 Maxwell2D Design。"
    if not candidates:
        raise ValueError(description + "\n工程中没有 Maxwell 2D 模型。")
    raise ValueError(
        description + "\n工程包含多个 Maxwell 2D 模型，请在 Maxwell2D Design 输入框中选择："
        + "、".join(candidates)
    )


def _report(progress: Progress, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:
            pass


def _script_object(app: Any, private_name: str, public_name: str) -> Any:
    obj = getattr(app, private_name, None)
    if obj is None:
        obj = getattr(app, public_name, None)
    if obj is None:
        raise MaxwellCircuitToolkitError(
            f"PyAEDT object exposes neither {private_name!r} nor {public_name!r}."
        )
    return obj


def get_project_variable_names(app: Any) -> list[str]:
    """Return AEDT project-variable names with one native GetVariables call."""
    project = _script_object(app, "_oproject", "oproject")
    return [str(v) for v in (project.GetVariables() or [])]


def get_independent_project_variable_names(app: Any) -> list[str]:
    """Return only independent AEDT project/global variable names.

    PyAEDT documents ``VariableManager.independent_project_variable_names``
    specifically for project variables whose values are independent constants.
    External Circuit Parameter Values can map these variables directly.  A
    dependent project variable (for example a geometry-derived ``$coil_R_n``)
    is intentionally excluded rather than being submitted to
    ``edit_external_circuit(parameters=...)``.
    """
    manager = getattr(app, "variable_manager", None)
    if manager is None:
        raise MaxwellCircuitToolkitError(
            "PyAEDT application exposes no variable_manager; cannot identify "
            "independent Maxwell Circuit project variables."
        )
    try:
        names = manager.independent_project_variable_names
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            "Could not read VariableManager.independent_project_variable_names: "
            f"{exc}"
        ) from exc
    return [str(v) for v in (names or [])]


def set_global_variables_low_level(
    app: Any,
    name_to_value: Mapping[str, Scalar],
    *,
    overwrite_existing: bool = True,
    verify: bool = True,
) -> None:
    """Batch-create/update project variables in one ``ChangeProperty`` call.

    New variables are placed under ``NewProps`` and declared ``VariableProp``;
    existing variables are placed under ``ChangedProps`` only when
    ``overwrite_existing`` is true.  The function performs one GetVariables
    call before the change and, when ``verify`` is true, one after it.
    """
    if not name_to_value:
        return

    normalized: list[tuple[str, str]] = []
    for raw_name, raw_value in name_to_value.items():
        name = str(raw_name).strip()
        if not name.startswith("$"):
            raise ValueError(f"Project/global variable must start with '$': {name!r}")
        normalized.append((name, str(raw_value)))

    project = _script_object(app, "_oproject", "oproject")
    existing = set(project.GetVariables() or [])

    new_props: list[Any] = ["NAME:NewProps"]
    changed_props: list[Any] = ["NAME:ChangedProps"]
    requested_names: list[str] = []

    for name, value in normalized:
        requested_names.append(name)
        if name in existing:
            if overwrite_existing:
                changed_props.append(["NAME:" + name, "Value:=", value])
        else:
            new_props.append(
                [
                    "NAME:" + name,
                    "PropType:=",
                    "VariableProp",
                    "UserDef:=",
                    True,
                    "Value:=",
                    value,
                ]
            )

    if len(new_props) == 1 and len(changed_props) == 1:
        return

    tab: list[Any] = [
        "NAME:ProjectVariableTab",
        ["NAME:PropServers", "ProjectVariables"],
    ]
    if len(new_props) > 1:
        tab.append(new_props)
    if len(changed_props) > 1:
        tab.append(changed_props)

    try:
        project.ChangeProperty(["NAME:AllTabs", tab])
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Batch project-variable ChangeProperty failed: {exc}"
        ) from exc

    refresh_aedt_variable_manager(app)
    if verify:
        after = set(project.GetVariables() or [])
        missing = [name for name in requested_names if name not in after]
        if missing:
            raise MaxwellCircuitToolkitError(
                "AEDT did not retain requested project variables: " + ", ".join(missing[:10])
            )


def ensure_position_variables(
    app: Any,
    count: int,
    *,
    pos_on_prefix: str = _DEFAULT_PREFIXES["pos_on"],
    pos_dur_prefix: str = _DEFAULT_PREFIXES["pos_dur"],
    geometry_z_prefix: str = _DEFAULT_PREFIXES["z_start"],
    geometry_length_prefix: str = _DEFAULT_PREFIXES["length"],
    fallback_on: str = _DEFAULT_INITIAL["pos_on"],
    fallback_duration: str = _DEFAULT_INITIAL["pos_dur"],
    use_geometry_defaults: bool = False,
    verify: bool = True,
) -> dict[str, str]:
    """Create missing ``$POSon_n``/``$POSdur_n`` project variables.

    Existing POS variables are preserved.  Missing variables are independent
    numeric project variables by default (``fallback_on``/``fallback_duration``),
    which makes them suitable as later Optimetrics variables.  Set
    ``use_geometry_defaults=True`` only when dependent initial expressions such
    as ``$POSon_n=$z_start_n`` are specifically desired.
    """
    if count < 1:
        raise ValueError("count must be >= 1")
    existing = set(get_project_variable_names(app))
    create: dict[str, str] = {}
    for i in range(1, count + 1):
        on_name = f"${pos_on_prefix}_{i}"
        dur_name = f"${pos_dur_prefix}_{i}"
        if on_name not in existing:
            z_ref = f"${geometry_z_prefix}_{i}"
            create[on_name] = (
                z_ref
                if use_geometry_defaults and z_ref in existing
                else normalize_aedt_scalar(fallback_on, "length")
            )
        if dur_name not in existing:
            len_ref = f"${geometry_length_prefix}_{i}"
            create[dur_name] = (
                len_ref
                if use_geometry_defaults and len_ref in existing
                else normalize_aedt_scalar(fallback_duration, "length")
            )
    if create:
        set_global_variables_low_level(
            app,
            create,
            overwrite_existing=False,
            verify=verify,
        )
    return create


def natural_winding_key(name: str) -> tuple[int, int, str]:
    """Sort names like Winding_2 before Winding_10."""
    match = re.search(r"(\d+)$", str(name))
    if match:
        return (0, int(match.group(1)), str(name).lower())
    return (1, 0, str(name).lower())




def winding_stage_index(name: str) -> int | None:
    """Return the trailing stage number from a winding name, if present."""
    match = re.search(r"(\d+)$", str(name))
    return int(match.group(1)) if match else None


def ensure_position_variables_for_indices(
    app: Any,
    indices: Sequence[int],
    *,
    pos_on_prefix: str = _DEFAULT_PREFIXES["pos_on"],
    pos_dur_prefix: str = _DEFAULT_PREFIXES["pos_dur"],
    geometry_z_prefix: str = _DEFAULT_PREFIXES["z_start"],
    geometry_length_prefix: str = _DEFAULT_PREFIXES["length"],
    fallback_on: str = _DEFAULT_INITIAL["pos_on"],
    fallback_duration: str = _DEFAULT_INITIAL["pos_dur"],
    use_geometry_defaults: bool = False,
    verify: bool = True,
) -> dict[str, str]:
    """Create missing POS variables for explicit accelerator stage indices."""
    clean = [int(i) for i in indices]
    if not clean or any(i < 1 for i in clean) or len(set(clean)) != len(clean):
        raise ValueError("indices must contain unique positive stage numbers")
    existing = set(get_project_variable_names(app))
    create: dict[str, str] = {}
    for i in clean:
        on_name = f"${pos_on_prefix}_{i}"
        dur_name = f"${pos_dur_prefix}_{i}"
        if on_name not in existing:
            z_ref = f"${geometry_z_prefix}_{i}"
            create[on_name] = (
                z_ref
                if use_geometry_defaults and z_ref in existing
                else normalize_aedt_scalar(fallback_on, "length")
            )
        if dur_name not in existing:
            len_ref = f"${geometry_length_prefix}_{i}"
            create[dur_name] = (
                len_ref
                if use_geometry_defaults and len_ref in existing
                else normalize_aedt_scalar(fallback_duration, "length")
            )
    if create:
        set_global_variables_low_level(
            app, create, overwrite_existing=False, verify=verify
        )
    return create


def ensure_esr_variables_for_indices(
    app: Any,
    indices: Sequence[int],
    *,
    esr_prefix: str = _DEFAULT_PREFIXES["esr"],
    fallback_esr: str = _DEFAULT_INITIAL["esr"],
    verify: bool = True,
) -> dict[str, str]:
    """Create missing per-stage storage-capacitor ESR project variables.

    For stage ``n`` the fixed project variable name is ``$ESR_n`` by default.
    Existing variables are preserved exactly; only missing variables are created.
    """
    clean = [int(i) for i in indices]
    if not clean or any(i < 1 for i in clean) or len(set(clean)) != len(clean):
        raise ValueError("indices must contain unique positive stage numbers")
    existing = set(get_project_variable_names(app))
    create: dict[str, str] = {}
    for i in clean:
        name = f"${esr_prefix}_{i}"
        if name not in existing:
            create[name] = normalize_aedt_scalar(fallback_esr, "resistance")
    if create:
        set_global_variables_low_level(
            app, create, overwrite_existing=False, verify=verify
        )
    return create


def ensure_storage_capacitor_variables_for_indices(
    app: Any,
    indices: Sequence[int],
    *,
    capacitance_prefix: str = _DEFAULT_PREFIXES["capacitance"],
    initial_voltage_variable: str = _DEFAULT_PREFIXES["initial_voltage"],
    fallback_capacitance: str = _DEFAULT_INITIAL["capacitance"],
    fallback_initial_voltage: str = _DEFAULT_INITIAL["initial_voltage"],
    verify: bool = True,
) -> dict[str, str]:
    """Create missing per-stage capacitance variables and one shared IC variable.

    Stage ``n`` uses ``$C_n`` by default, while every storage capacitor uses
    the same project variable ``$V`` for its ``IC`` property. Existing
    variables are preserved exactly; only missing variables are created.
    """
    clean = [int(i) for i in indices]
    if not clean or any(i < 1 for i in clean) or len(set(clean)) != len(clean):
        raise ValueError("indices must contain unique positive stage numbers")
    existing = set(get_project_variable_names(app))
    create: dict[str, str] = {}
    for i in clean:
        name = f"${capacitance_prefix}_{i}"
        if name not in existing:
            create[name] = normalize_aedt_scalar(fallback_capacitance, "capacitance")
    vinit_name = str(initial_voltage_variable).strip()
    if not vinit_name:
        raise ValueError("initial_voltage_variable must not be empty")
    if not vinit_name.startswith("$"):
        vinit_name = "$" + vinit_name
    if vinit_name not in existing:
        create[vinit_name] = normalize_aedt_scalar(fallback_initial_voltage, "voltage")
    if create:
        set_global_variables_low_level(
            app, create, overwrite_existing=False, verify=verify
        )
    return create


def ensure_last_resistance_variable(
    app: Any,
    *,
    variable_name: str = _DEFAULT_PREFIXES["last_resistance"],
    fallback_value: str = _DEFAULT_INITIAL["last_resistance"],
    verify: bool = True,
) -> dict[str, str]:
    """Create the shared last-stage return-resistance variable when missing.

    ``variable_name`` may be supplied with or without the project-variable
    ``$`` prefix.  An existing value is preserved exactly.
    """
    name = str(variable_name).strip()
    if not name:
        raise ValueError("variable_name must not be empty")
    if not name.startswith("$"):
        name = "$" + name
    if name in set(get_project_variable_names(app)):
        return {}
    create = {name: normalize_aedt_scalar(fallback_value, "resistance")}
    set_global_variables_low_level(
        app, create, overwrite_existing=False, verify=verify
    )
    return create


def ensure_projectile_initial_z_variable(
    app: Any,
    *,
    variable_name: str = PROJECTILE_INITIAL_Z_VARIABLE,
    fallback_value: str = PROJECTILE_INITIAL_Z_DEFAULT,
    verify: bool = True,
) -> dict[str, str]:
    """Create the projectile initial-Z offset without replacing an existing value."""
    name = str(variable_name).strip()
    if not name:
        raise ValueError("variable_name must not be empty")
    if not name.startswith("$"):
        name = "$" + name
    if name in set(get_project_variable_names(app)):
        return {}
    create = {name: normalize_aedt_scalar(fallback_value, "length")}
    set_global_variables_low_level(
        app, create, overwrite_existing=False, verify=verify
    )
    return create


def ensure_initial_position_variables(
    app: Any,
    *,
    mode: str = INITIAL_POSITION_ABSOLUTE,
    coil_length_prefix: str = "coil_Len",
    variable_name: str = PROJECTILE_INITIAL_Z_VARIABLE,
    fallback_value: str = PROJECTILE_INITIAL_Z_DEFAULT,
    verify: bool = True,
) -> dict[str, str]:
    """Create both initial-position variables and apply the selected mode."""
    updates = initial_position_updates(app, mode, coil_length_prefix, variable_name, fallback_value)
    set_global_variables_low_level(app, updates, overwrite_existing=True, verify=verify)
    if mode == INITIAL_POSITION_NORMALIZED:
        validate_normalized_initial_position(app, coil_length_prefix)
    return updates


def _component_name(component: Any) -> str:
    for attr in ("name", "composed_name", "instance_name"):
        value = getattr(component, attr, None)
        if value:
            return str(value)
    try:
        return str(component.parameters["DeviceName"])
    except Exception:
        return str(component)


def _parameter_mapping(component: Any) -> Any:
    mapping = getattr(component, "parameters", None)
    if mapping is None:
        raise MaxwellCircuitToolkitError(
            f"Circuit component {_component_name(component)!r} has no parameters mapping."
        )
    return mapping


def set_component_parameter(
    component: Any,
    names: str | Sequence[str],
    value: Scalar,
    *,
    allow_new_key: bool = True,
) -> str:
    """Set one component parameter, matching existing keys case-insensitively.

    Returns the actual key used.  ``names`` can contain aliases such as
    ``("Ron", "RON")`` for compatibility across AEDT releases.
    """
    aliases = [names] if isinstance(names, str) else list(names)
    params = _parameter_mapping(component)
    try:
        keys = list(params.keys())
    except Exception:
        keys = []
    by_lower = {str(k).lower(): str(k) for k in keys}
    chosen = None
    for candidate in aliases:
        if str(candidate).lower() in by_lower:
            chosen = by_lower[str(candidate).lower()]
            break
    if chosen is None:
        if not allow_new_key:
            raise MaxwellCircuitToolkitError(
                f"None of parameter names {aliases!r} exist on {_component_name(component)!r}; "
                f"available={keys!r}"
            )
        chosen = str(aliases[0])
    try:
        params[chosen] = str(value)
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not set {_component_name(component)!r}.{chosen}={value!r}: {exc}"
        ) from exc
    return chosen


def get_winding_components(circuit: Any) -> list[Any]:
    """Return winding components from a Maxwell Circuit, naturally sorted."""
    components = circuit.modeler.schematic.components
    result: list[Any] = []
    iterable = components.values() if hasattr(components, "values") else components
    for component in iterable:
        try:
            info = component.parameters["Info"]
        except Exception:
            info = None
        if str(info).strip().lower() == "winding":
            result.append(component)
    result.sort(key=lambda c: natural_winding_key(_component_name(c)))
    return result


def create_external_circuit_design(
    maxwell_app: Any,
    circuit_design: str,
    *,
    delete_existing: bool = True,
) -> Any:
    """Create a Maxwell Circuit containing all External windings.

    AEDT 2024 R2 can reserve a deleted Circuit name until the end of the
    session. Rename the old Circuit before replacement to free its name,
    then remove the old design only after the new Circuit has been created.
    """
    project = _script_object(maxwell_app, "_oproject", "oproject")
    designs = {
        str(design.GetName()).rsplit(";", 1)[-1]: design
        for design in project.GetDesigns() or []
    }
    previous = designs.get(circuit_design)
    backup_name = None
    if previous is not None:
        if not delete_existing:
            raise MaxwellCircuitToolkitError(f"Circuit design {circuit_design!r} already exists.")
        if previous.GetDesignType() != "Maxwell Circuit":
            raise MaxwellCircuitToolkitError(
                f"Cannot replace {circuit_design!r}: it is not a Maxwell Circuit design."
            )
        backup_name = f"{circuit_design}__replaced"
        suffix = 1
        while backup_name in designs:
            backup_name = f"{circuit_design}__replaced_{suffix}"
            suffix += 1
        previous.RenameDesignInstance(circuit_design, backup_name)
        project.SetActiveDesign(maxwell_app.design_name)
    try:
        circuit = maxwell_app.create_external_circuit(circuit_design=circuit_design)
    except Exception:
        if backup_name is not None:
            current_names = {
                str(design.GetName()).rsplit(";", 1)[-1]
                for design in project.GetDesigns() or []
            }
            if circuit_design not in current_names:
                previous.RenameDesignInstance(backup_name, circuit_design)
        raise
    if not circuit:
        if backup_name is not None:
            previous.RenameDesignInstance(backup_name, circuit_design)
        raise MaxwellCircuitToolkitError(
            "Maxwell2d.create_external_circuit() failed. Ensure all requested windings "
            "are Type=External and the Maxwell design is Transient."
        )
    if backup_name is not None:
        project.DeleteDesign(backup_name)
    return circuit



def _schematic_editor(circuit: Any) -> Any:
    """Return the native AEDT SchematicEditor object.

    Maxwell Scripting Guide documents ``oDesign.SetActiveEditor("SchematicEditor")``
    as the native entry point used by Schematic Editor commands such as
    GetComponentPins, GetComponentPinLocation, Wire, Rotate and FlipHorizontal.
    """
    design = _script_object(circuit, "_odesign", "odesign")
    try:
        return design.SetActiveEditor("SchematicEditor")
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not activate AEDT SchematicEditor: {exc}"
        ) from exc


def _component_editor_id(component: Any) -> str:
    """Return the AEDT Schematic Editor ID for a CircuitComponent."""
    for attr in ("composed_name", "composedname"):
        value = getattr(component, attr, None)
        if value:
            return str(value)
    # Some PyAEDT/fake objects expose the raw schematic ID directly.
    for attr in ("schematic_id", "id"):
        value = getattr(component, attr, None)
        if value is not None and str(value):
            return str(value)
    raise MaxwellCircuitToolkitError(
        f"Could not determine Schematic Editor ID for {_component_name(component)!r}."
    )


def get_component_pin_names(circuit: Any, component: Any) -> list[str]:
    """Return native pin names using ``oEditor.GetComponentPins``.

    The function returns the native AEDT pin identifiers for diagnostics and
    one-terminal schematic objects.  v0.8.0 does not infer electrical meaning
    from returned order, spelling, or coordinates for supported components.
    """
    editor = _schematic_editor(circuit)
    comp_id = _component_editor_id(component)
    try:
        pins = list(editor.GetComponentPins(comp_id) or [])
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"GetComponentPins failed for {comp_id!r}: {exc}"
        ) from exc
    if not pins:
        raise MaxwellCircuitToolkitError(f"Component {comp_id!r} exposes no native schematic pins.")
    return [str(p) for p in pins]


def _parse_editor_coord(value: Any) -> float:
    """Parse GetComponentPinLocation output (number or 'X=number'/'Y=number')."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if "=" in text:
        text = text.split("=", 1)[1].strip()
    # AEDT returns schematic coordinates as plain SI numbers here.
    return float(text)


def get_component_pin_location(circuit: Any, component: Any, pin_name: str) -> tuple[float, float]:
    """Return one native schematic pin location with GetComponentPinLocation."""
    editor = _schematic_editor(circuit)
    comp_id = _component_editor_id(component)
    try:
        x = _parse_editor_coord(editor.GetComponentPinLocation(comp_id, str(pin_name), True))
        y = _parse_editor_coord(editor.GetComponentPinLocation(comp_id, str(pin_name), False))
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"GetComponentPinLocation failed for {comp_id!r}/{pin_name!r}: {exc}"
        ) from exc
    return x, y


# Fixed native pin identities for the Maxwell Circuit components used by this toolkit.
#
# SW_V4 was established by the user's four-distinct-net experiment.  These
# names are identities, not screen positions; Rotate changes only coordinates.
SW_V4_MAIN_1_PIN = "n1"
SW_V4_MAIN_2_PIN = "n2"
SW_V4_CONTROL_PLUS_PIN = "n3"
SW_V4_CONTROL_MINUS_PIN = "n4"
SW_I4_MAIN_1_PIN = "n1"
SW_I4_MAIN_2_PIN = "n2"
SW_I4_SENSE_PLUS_PIN = "n3"
SW_I4_SENSE_MINUS_PIN = "n4"

# The 2026-08-08 AEDT component-library survey established the native names
# and terminal order for every component used below.  These are fixed identities.
WINDING_LEFT_PIN = "n1"
WINDING_RIGHT_PIN = "n2"
RESISTOR_LEFT_PIN = "n1"
RESISTOR_RIGHT_PIN = "n2"
DIODE_ANODE_PIN = "n1"
DIODE_CATHODE_PIN = "n2"
VPULSE_POSITIVE_PIN = "n1"
VPULSE_NEGATIVE_PIN = "n2"
VPWL_POSITIVE_PIN = "n1"
VPWL_NEGATIVE_PIN = "n2"
# Probes:VoltmeterG exposes one native terminal, n2; the other is grounded.
VOLTMETER_G_INPUT_PIN = "n2"
# Probes:Ammeter measures current from n1 (+) to n2 (-).
AMMETER_POSITIVE_PIN = "n1"
AMMETER_NEGATIVE_PIN = "n2"

# Cap's initial voltage is V(n1)-V(n2): n1 is positive, n2 is negative.
# Rotate 270 degrees so positive n1 is above negative n2. Pin identities,
# rather than screen positions, determine the electrical connections.
CAPACITOR_POSITIVE_PIN = "n1"
CAPACITOR_NEGATIVE_PIN = "n2"
CAPACITOR_STAGE_NODE_PIN = CAPACITOR_POSITIVE_PIN
CAPACITOR_ESR_PIN = CAPACITOR_NEGATIVE_PIN
ESR_CAPACITOR_PIN = "n2"
ESR_GROUND_PIN = "n1"


def _ground_pin_name(component: Any) -> str:
    """Return PyAEDT's synthetic Ground/GPort pin name directly."""
    return str(component.pins[0].name)


def rotate_ccw_once(circuit: Any, component: Any) -> None:
    """Apply one +90 degree counter-clockwise Schematic Editor rotation.

    Used for the fixed VPULSE shunt resistor and each capacitor ESR resistor.
    The rotation changes geometry
    only; native pin identities remain fixed.
    """
    editor = _schematic_editor(circuit)
    comp_id = _component_editor_id(component)
    selections = ["NAME:Selections", "Selections:=", [comp_id]]
    try:
        editor.Rotate(
            selections,
            [
                "NAME:RotateParameters",
                "Degrees:=",
                90,
                "Disconnect:=",
                False,
                "Rubberband:=",
                False,
            ],
        )
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not rotate {_component_name(component)!r} once CCW: {exc}"
        ) from exc
    if hasattr(component, "_pins"):
        try:
            component._pins = []
        except Exception:
            pass


def rotate_ccw_three_times(circuit: Any, component: Any) -> None:
    """Apply three discrete +90-degree rotations without mirroring.

    This matches the manual GUI sequence confirmed for SW_V4 and is also used
    to orient the simulated-SCR diode vertically while preserving native pin
    identities.
    """
    editor = _schematic_editor(circuit)
    comp_id = _component_editor_id(component)
    selections = ["NAME:Selections", "Selections:=", [comp_id]]
    try:
        for _ in range(3):
            editor.Rotate(
                selections,
                [
                    "NAME:RotateParameters",
                    "Degrees:=",
                    90,
                    "Disconnect:=",
                    False,
                    "Rubberband:=",
                    False,
                ],
            )
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not rotate {_component_name(component)!r} three times CCW: {exc}"
        ) from exc

    if hasattr(component, "_pins"):
        try:
            component._pins = []
        except Exception:
            pass


def rotate_ccw_and_flip_horizontal(circuit: Any, component: Any) -> None:
    """Legacy transform retained for API compatibility.

    New accelerator topologies must use :func:`rotate_ccw_three_times`.
    """
    editor = _schematic_editor(circuit)
    comp_id = _component_editor_id(component)
    selections = ["NAME:Selections", "Selections:=", [comp_id]]
    try:
        editor.Rotate(
            selections,
            [
                "NAME:RotateParameters", "Degrees:=", 90,
                "Disconnect:=", False, "Rubberband:=", False,
            ],
        )
        editor.FlipHorizontal(
            selections,
            ["NAME:FlipParameters", "Disconnect:=", False, "Rubberband:=", False],
        )
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not apply legacy rotate/flip to {_component_name(component)!r}: {exc}"
        ) from exc
    if hasattr(component, "_pins"):
        try:
            component._pins = []
        except Exception:
            pass

def _pin_object(component: Any, pin_name: str) -> Any:
    """Return a CircuitPins-like object by *name*, never by list index."""
    try:
        pins = list(component.pins)
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not read pins on {_component_name(component)!r}: {exc}"
        ) from exc
    for pin in pins:
        if str(getattr(pin, "name", "")) == str(pin_name):
            return pin
    raise MaxwellCircuitToolkitError(
        f"Pin {pin_name!r} not found on {_component_name(component)!r}; "
        f"available={[getattr(p, 'name', '') for p in pins]!r}."
    )


def _pin_xy_in_schematic_units(pin: Any) -> tuple[float, float]:
    try:
        loc = list(pin.location)
        if len(loc) != 2:
            raise ValueError(loc)
        return float(loc[0]), float(loc[1])
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            f"Could not read schematic pin location for {getattr(pin, 'name', '<pin>')!r}: {exc}"
        ) from exc


def _create_wire_points(circuit: Any, points: Sequence[Sequence[float]], *, label: str) -> Any:
    """Create one real schematic wire with PyAEDT ``create_wire``.

    PyAEDT 0.25 maps this directly to Schematic Editor ``oEditor.CreateWire``
    and performs the schematic-unit-to-meter conversion required by AEDT.
    """
    clean: list[list[float]] = []
    for p in points:
        pt = [float(p[0]), float(p[1])]
        if not clean or pt != clean[-1]:
            clean.append(pt)
    if len(clean) < 2:
        raise MaxwellCircuitToolkitError(f"Degenerate wire requested for {label}: {clean!r}")
    try:
        wire = circuit.modeler.schematic.create_wire(clean)
    except Exception as exc:
        raise MaxwellCircuitToolkitError(f"CreateWire failed for {label}: {exc}") from exc
    if not wire:
        raise MaxwellCircuitToolkitError(f"CreateWire returned failure for {label}: {clean!r}")
    return wire


def _schematic_unit_meter_scale(circuit: Any) -> float:
    """Return meters per current schematic drawing unit.

    ``GetComponentPinLocation`` returns native editor coordinates in meters,
    while PyAEDT ``create_wire(points)`` expects points in ``schematic_units``
    and converts them back to meters before calling ``oEditor.CreateWire``.
    """
    unit = str(
        getattr(getattr(circuit, "modeler", None), "schematic_units", "")
        or getattr(getattr(getattr(circuit, "modeler", None), "schematic", None), "schematic_units", "")
        or "meter"
    ).strip().lower()
    scales = {
        "meter": 1.0, "m": 1.0,
        "mm": 1e-3, "millimeter": 1e-3,
        "cm": 1e-2, "centimeter": 1e-2,
        "um": 1e-6, "micrometer": 1e-6,
        "nm": 1e-9, "nanometer": 1e-9,
        "in": 0.0254, "inch": 0.0254,
        "mil": 0.0000254,
    }
    if unit not in scales:
        raise MaxwellCircuitToolkitError(
            f"Unsupported schematic unit {unit!r} while converting native pin coordinates."
        )
    return scales[unit]


def _native_pin_xy_in_schematic_units(
    circuit: Any, component: Any, pin_name: str
) -> tuple[float, float]:
    """Get a transformed native pin coordinate and convert meters to sheet units."""
    x_m, y_m = get_component_pin_location(circuit, component, pin_name)
    scale = _schematic_unit_meter_scale(circuit)
    return x_m / scale, y_m / scale


def _wire_endpoint_xy(circuit: Any, component: Any, pin_name: str) -> tuple[float, float]:
    """Return the authoritative endpoint coordinate used for drawing wires.

    For ordinary schematic components, use Schematic Editor
    ``GetComponentPinLocation`` and convert its meter coordinates into the
    active schematic drawing units.  This avoids a real PyAEDT/AEDT failure
    observed after SW_V4 rotation where ``CircuitPins.location`` pointed at a
    neighbouring transformed pin and both switch terminal pairs were shorted.

    GPort/PagePort/IPort objects are different: ``GetComponentPins`` can be
    empty and PyAEDT intentionally exposes a synthetic port pin, so retain the
    synthetic ``CircuitPins.location`` path for those objects.
    """
    comp_id = _component_editor_id(component)
    if "Port@" in comp_id:
        return _pin_xy_in_schematic_units(_pin_object(component, pin_name))
    return _native_pin_xy_in_schematic_units(circuit, component, pin_name)

def wire_component_pins(
    circuit: Any,
    first_component: Any,
    first_pin: str,
    second_component: Any,
    second_pin: str,
    *,
    route: str = "manhattan_x_first",
) -> Any:
    """Wire two *named* pins with explicit geometric wire points.

    Pin identities are supplied explicitly by the caller.  The function only
    resolves their current post-transform coordinates and calls PyAEDT
    ``create_wire`` (native ``oEditor.CreateWire``); it performs no pin-semantic
    inference or remapping.

    ``route='straight'`` creates one segment.  The default Manhattan route goes
    horizontally from the first pin to the second pin's X coordinate and then
    vertically to the second pin.  If the pins already share X or Y, a straight
    wire is used.
    """
    # Use native editor coordinates for ordinary components.  Do not use
    # CircuitPins.location here after symbol transforms; real AEDT runs showed
    # that stale PyAEDT pin coordinates can cause a wire intended for one pin to
    # land on its neighbour, shorting the SW_V4 main/control pairs.
    a = _wire_endpoint_xy(circuit, first_component, first_pin)
    b = _wire_endpoint_xy(circuit, second_component, second_pin)
    tol = 1e-9
    if route == "straight" or abs(a[0] - b[0]) < tol or abs(a[1] - b[1]) < tol:
        points = [a, b]
    elif route == "manhattan_y_first":
        points = [a, [a[0], b[1]], b]
    else:
        points = [a, [b[0], a[1]], b]
    return _create_wire_points(
        circuit,
        points,
        label=f"{_component_name(first_component)}:{first_pin} -> "
        f"{_component_name(second_component)}:{second_pin}",
    )

def create_voltage_switch_model(
    circuit: Any,
    *,
    name: str = _DEFAULT_SWITCH["model_name"],
    ron: str = _DEFAULT_SWITCH["Ron"],
    roff: str = _DEFAULT_SWITCH["Roff"],
    von: str = _DEFAULT_SWITCH["Von"],
    voff: str = _DEFAULT_SWITCH["Voff"],
    location: Sequence[float] = (0.0, 0.0),
) -> Any:
    """Place one shared ``SW_VModel`` and set Ron/Roff/Von/Voff."""
    model = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Passive Elements",
        component_name="SW_VModel",
        location=list(location),
        angle=0,
    )
    if not model:
        raise MaxwellCircuitToolkitError("Failed to create SW_VModel component.")
    # ``name=`` sets the schematic instance label only.  The model definition
    # itself is exported through @DeviceName, whose library default is
    # literally ``ModelName``.  Set DeviceName explicitly so every SW_V4 MOD
    # reference resolves to the intended shared model name.
    set_component_parameter(model, ("DeviceName",), name)
    set_component_parameter(model, ("Ron", "RON"), ron)
    set_component_parameter(model, ("Roff", "ROFF"), roff)
    set_component_parameter(model, ("Von", "VON"), von)
    set_component_parameter(model, ("Voff", "VOFF"), voff)
    return model




def create_resistor(
    circuit: Any,
    *,
    name: str,
    value: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Place a Maxwell Circuit resistor with a numeric or AEDT-expression value."""
    schematic = circuit.modeler.schematic
    creator = getattr(schematic, "create_resistor", None)
    if creator is not None:
        resistor = creator(name=name, value=value, location=list(location), angle=angle)
    else:
        resistor = schematic.create_component(
            name=name,
            component_library="Passive Elements",
            component_name="Res",
            location=list(location),
            angle=angle,
        )
        if resistor:
            set_component_parameter(resistor, ("R", "Resistance"), value)
    if not resistor:
        raise MaxwellCircuitToolkitError(f"Failed to create resistor {name!r}.")
    set_component_parameter(resistor, ("R", "Resistance"), value)
    return resistor


def create_grounded_voltmeter(
    circuit: Any,
    *,
    name: str,
    location: Sequence[float],
) -> Any:
    """Create a named VoltmeterG, including its exported Name property.

    The library adds the I prefix to LabelID and netlist names, so VC_1
    appears as IVC_1, matching Maxwell's native probe naming convention.
    """
    probe = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Probes",
        component_name="VoltmeterG",
        location=list(location),
        angle=0,
    )
    if not probe:
        raise MaxwellCircuitToolkitError(f"Failed to create VoltmeterG {name!r}.")
    set_component_parameter(probe, "Name", name, allow_new_key=False)
    return probe


def create_ammeter(
    circuit: Any,
    *,
    name: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Create a named, two-terminal Maxwell Circuit Ammeter probe."""
    probe = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Probes",
        component_name="Ammeter",
        location=list(location),
        angle=angle,
    )
    if not probe:
        raise MaxwellCircuitToolkitError(f"Failed to create Ammeter {name!r}.")
    set_component_parameter(probe, "Name", name, allow_new_key=False)
    return probe


def _add_stage_voltage_probes(
    circuit: Any,
    stage_index: int,
    capacitor: Any,
    control_source: Any,
) -> tuple[Any, Any]:
    """Branch voltage probes from the capacitor and control-source positives."""
    cap_x, cap_y = _native_pin_xy_in_schematic_units(circuit, capacitor, CAPACITOR_POSITIVE_PIN)
    ctrl_x, ctrl_y = _native_pin_xy_in_schematic_units(circuit, control_source, VPULSE_POSITIVE_PIN)
    vc = create_grounded_voltmeter(circuit, name=f"VC_{stage_index}", location=[cap_x - 300, cap_y + 700])
    ctrl = create_grounded_voltmeter(
        circuit, name=f"CTRL_{stage_index}", location=[ctrl_x - 300, ctrl_y + 200]
    )
    wire_component_pins(circuit, capacitor, CAPACITOR_POSITIVE_PIN, vc, VOLTMETER_G_INPUT_PIN)
    # VPWL and VPULSE both expose their positive terminal as native n1.
    wire_component_pins(circuit, control_source, VPULSE_POSITIVE_PIN, ctrl, VOLTMETER_G_INPUT_PIN)
    return vc, ctrl


def create_storage_capacitor(
    circuit: Any,
    *,
    name: str,
    capacitance: str,
    initial_voltage: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Create one storage capacitor with its positive terminal above negative.

    The fixed native terminals are n1 (+) and n2 (-). Three +90 degree
    rotations orient n1 toward the winding and n2 toward the ground branch.
    """
    capacitor = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Passive Elements",
        component_name="Cap",
        location=list(location),
        angle=angle,
    )
    if not capacitor:
        raise MaxwellCircuitToolkitError(f"Failed to create capacitor {name!r}.")
    set_component_parameter(capacitor, ("C", "Capacitance"), capacitance)
    set_component_parameter(capacitor, ("IC",), initial_voltage)
    rotate_ccw_three_times(circuit, capacitor)
    return capacitor


def create_storage_esr_resistor(
    circuit: Any,
    *,
    name: str,
    value: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Create one storage-capacitor ESR resistor and rotate it once CCW."""
    resistor = create_resistor(
        circuit, name=name, value=value, location=location, angle=angle
    )
    rotate_ccw_once(circuit, resistor)
    return resistor


def create_vpulse_shunt_resistor(
    circuit: Any,
    *,
    name: str,
    location: Sequence[float],
    value: str = _DEFAULT_PULSE["shunt_resistance"],
    angle: int | float = 0,
) -> Any:
    """Create the VPULSE shunt and rotate it once counter-clockwise.

    The accelerator generator always calls this with ``angle=0``.  One native
    +90 degree Rotate is then applied so the resistor is vertical while its
    fixed native pins remain n1/n2.
    """
    resistor = create_resistor(
        circuit, name=name, value=value, location=location, angle=angle
    )
    rotate_ccw_once(circuit, resistor)
    return resistor


def create_coil_series_resistor(
    circuit: Any,
    *,
    name: str,
    value: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Place the explicit coil DC-resistance element, usually ``$coil_R_n``."""
    return create_resistor(
        circuit, name=name, value=value, location=location, angle=angle
    )


def create_diode_model(
    circuit: Any,
    *,
    name: str = _DEFAULT_DIODE["model_name"],
    parameters: Mapping[str, Scalar] | None = None,
    location: Sequence[float] = (0.0, 0.0),
) -> Any:
    """Place one shared Maxwell Circuit ``DIODE_Model`` data element.

    AEDT requires every DIODE to reference a diode model through ``MOD``.
    One model data element may be shared by any number of diode instances.
    Native AEDT defaults are retained for parameters not supplied by the caller.
    """
    model = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Passive Elements",
        component_name="DIODE_Model",
        location=list(location),
        angle=0,
    )
    if not model:
        raise MaxwellCircuitToolkitError("Failed to create DIODE_Model component.")
    # As with SW_VModel, the schematic instance name does not populate the
    # model-data ``DeviceName`` parameter.  DIODE instances reference this
    # exact string through MOD, so set it explicitly instead of leaving the
    # AEDT library default ``ModelName``.
    set_component_parameter(model, ("DeviceName",), name)
    model_parameters = _DEFAULT_DIODE_PARAMETERS if parameters is None else parameters
    for key, value in model_parameters.items():
        set_component_parameter(model, (str(key),), value, allow_new_key=False)
    return model


def create_diode(
    circuit: Any,
    *,
    name: str,
    model_name: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Place a Maxwell Circuit DIODE and reference ``model_name`` through MOD."""
    schematic = circuit.modeler.schematic
    creator = getattr(schematic, "create_diode", None)
    if creator is not None:
        diode = creator(name=name, location=list(location), angle=angle)
    else:
        diode = schematic.create_component(
            name=name,
            component_library="Passive Elements",
            component_name="DIODE",
            location=list(location),
            angle=angle,
        )
    if not diode:
        raise MaxwellCircuitToolkitError(f"Failed to create diode {name!r}.")
    set_component_parameter(diode, ("MOD", "Mod", "mod"), model_name)
    return diode


def create_ground(
    circuit: Any,
    *,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Create a Maxwell Circuit ground symbol using the public schematic API."""
    ground = circuit.modeler.schematic.create_gnd(location=list(location), angle=angle)
    if not ground:
        raise MaxwellCircuitToolkitError("Failed to create circuit ground.")
    return ground


def create_current_switch_model(
    circuit: Any, *, name: str, ron: str, roff: str, ion: str, ioff: str,
    location: Sequence[float],
) -> Any:
    """Place a shared CSW model with distinct trigger and holding currents."""
    model = circuit.modeler.schematic.create_component(
        name=name, component_library="Passive Elements", component_name="SW_IModel",
        location=list(location), angle=0,
    )
    if not model:
        raise MaxwellCircuitToolkitError("Failed to create SW_IModel component.")
    for key, value in (("DeviceName", name), ("Ron", ron), ("Roff", roff),
                       ("Ion", ion), ("Ioff", ioff)):
        set_component_parameter(model, key, value, allow_new_key=False)
    return model


def create_current_controlled_switch(
    circuit: Any, *, name: str, model_name: str, location: Sequence[float],
) -> Any:
    """Place the four-terminal SW_I4 with its own zero-volt current input."""
    switch = circuit.modeler.schematic.create_component(
        name=name, component_library="Passive Elements", component_name="SW_I4",
        location=list(location), angle=0,
    )
    if not switch:
        raise MaxwellCircuitToolkitError(f"Failed to create SW_I4 {name!r}.")
    set_component_parameter(switch, ("MOD", "Mod", "mod"), model_name)
    rotate_ccw_three_times(circuit, switch)
    return switch


def create_voltage_controlled_switch(
    circuit: Any,
    *,
    name: str,
    model_name: str,
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Place ``SW_V4`` and point its MOD parameter at the shared model."""
    switch = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Passive Elements",
        component_name="SW_V4",
        location=list(location),
        angle=angle,
    )
    if not switch:
        raise MaxwellCircuitToolkitError(f"Failed to create voltage-controlled switch {name!r}.")
    set_component_parameter(switch, ("MOD", "Mod", "mod"), model_name)
    # Visual placement only: three separate +90 degree counter-clockwise
    # Rotate operations, no flip. Pin identities remain the fixed n1..n4 map.
    rotate_ccw_three_times(circuit, switch)
    return switch


def create_position_vpulse(
    circuit: Any,
    *,
    name: str,
    td: str,
    pw: str,
    location: Sequence[float],
    period: str = _DEFAULT_PULSE["Period"],
    v1: str = _DEFAULT_PULSE["V1"],
    v2: str = _DEFAULT_PULSE["V2"],
    tr: str = _DEFAULT_PULSE["Tr"],
    tf: str = _DEFAULT_PULSE["Tf"],
    angle: int | float = 0,
) -> Any:
    """Place a Maxwell ``VPulse`` whose independent variable is position."""
    pulse = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Sources",
        component_name="VPulse",
        location=list(location),
        angle=angle,
    )
    if not pulse:
        raise MaxwellCircuitToolkitError(f"Failed to create VPulse {name!r}.")
    for key, aliases, val in (
        ("Type", ("Type", "TYPE"), "POS"),
        ("V1", ("V1",), v1),
        ("V2", ("V2",), v2),
        ("Td", ("Td", "TD"), td),
        ("Tr", ("Tr", "TR"), tr),
        ("Tf", ("Tf", "TF"), tf),
        ("Pw", ("Pw", "PW"), pw),
        ("Period", ("Period", "PERIOD"), period),
    ):
        set_component_parameter(pulse, aliases, val)
    return pulse


def create_position_vpwl(
    circuit: Any,
    *,
    name: str,
    points: Sequence[tuple[str, str]],
    location: Sequence[float],
    angle: int | float = 0,
) -> Any:
    """Place a position-controlled VPWL using the surveyed AEDT property names."""
    if not 1 <= len(points) <= 20:
        raise ValueError("VPWL requires between 1 and 20 position-voltage points.")
    source = circuit.modeler.schematic.create_component(
        name=name,
        component_library="Sources",
        component_name="VPWL",
        location=list(location),
        angle=angle,
    )
    if not source:
        raise MaxwellCircuitToolkitError(f"Failed to create VPWL {name!r}.")
    set_component_parameter(source, ("Type", "TYPE"), "POS", allow_new_key=False)
    for index, (position, voltage) in enumerate(points, start=1):
        set_component_parameter(source, f"T{index}", position, allow_new_key=False)
        set_component_parameter(source, f"V{index}", voltage, allow_new_key=False)
    return source


def connect_winding_to_switch(circuit: Any, winding: Any, switch: Any) -> None:
    """Connect fixed Winding n2 to fixed SW_V4 main terminal n1."""
    wire_component_pins(circuit, winding, WINDING_RIGHT_PIN, switch, SW_V4_MAIN_1_PIN)


def connect_vpulse_to_switch_control(circuit: Any, pulse: Any, switch: Any) -> None:
    """Connect a surveyed two-terminal voltage source to the SW_V4 control pair.

    Fixed mapping established by the user's four-distinct-net experiment:
    n3 is control+, n4 is control-.
    """
    wire_component_pins(
        circuit, pulse, VPULSE_POSITIVE_PIN, switch, SW_V4_CONTROL_PLUS_PIN,
        route="manhattan_y_first",
    )
    wire_component_pins(
        circuit, pulse, VPULSE_NEGATIVE_PIN, switch, SW_V4_CONTROL_MINUS_PIN
    )


def connect_resistor_across_vpulse(
    circuit: Any,
    pulse: Any,
    resistor: Any,
) -> None:
    """Connect a resistor directly across source n2(-)/n1(+)."""
    wire_component_pins(
        circuit, pulse, VPULSE_NEGATIVE_PIN, resistor, RESISTOR_LEFT_PIN
    )
    wire_component_pins(
        circuit, pulse, VPULSE_POSITIVE_PIN, resistor, RESISTOR_RIGHT_PIN
    )


def connect_storage_capacitor_branch(
    circuit: Any,
    winding: Any,
    capacitor: Any,
    esr_resistor: Any,
    ground: Any,
) -> None:
    """Connect one fixed storage-capacitor/ESR branch for a Boost stage.

    Winding.n1 is the stage-input node.  For n>1 it is also the node fed by
    DIODE_(n-1).n2; for n=1 it is simply the first-stage input node.

    Cap is rotated 270 degrees and ESR 90 degrees. Their fixed roles are::

        Winding.n1 -- Cap.n1 (+)
        Cap.n2 (-) -- ESR.n2
        ESR.n1 -- GND

    No pin-order, coordinate, name-candidate, or semantic inference is used.
    """
    gp = _ground_pin_name(ground)
    wire_component_pins(
        circuit, winding, WINDING_LEFT_PIN, capacitor, CAPACITOR_STAGE_NODE_PIN,
        route="manhattan_y_first",
    )
    wire_component_pins(
        circuit, capacitor, CAPACITOR_ESR_PIN, esr_resistor, ESR_CAPACITOR_PIN
    )
    wire_component_pins(
        circuit, esr_resistor, ESR_GROUND_PIN, ground, gp
    )


def connect_capacitor_freewheel_branch(
    circuit: Any,
    capacitor: Any,
    diode: Any,
    ammeter: Any,
    ground: Any,
) -> None:
    """Connect ground -> Fw (+/-) -> diode (anode/cathode) -> Cap (+).

    Fw's positive terminal has its own ground; it must not join Cap (-),
    which remains above the capacitor's series ESR.
    """
    wire_component_pins(
        circuit, capacitor, CAPACITOR_POSITIVE_PIN, diode, DIODE_CATHODE_PIN
    )
    wire_component_pins(
        circuit, diode, DIODE_ANODE_PIN, ammeter, AMMETER_NEGATIVE_PIN
    )
    wire_component_pins(
        circuit, ammeter, AMMETER_POSITIVE_PIN, ground, _ground_pin_name(ground)
    )


def connect_single_boost_stage(
    circuit: Any,
    winding: Any,
    resistor: Any,
    switch: Any,
    pulse: Any,
    diode: Any,
    pulse_ground: Any,
    control_ground: Any,
    main_ground: Any,
) -> None:
    """Wire one Boost stage using only fixed native pin identities.

    Fixed topology::

        Winding.n2 -- R_coil.n1
        R_coil.n2 -- DIODE.n1
        R_coil.n2 -- SW_V4.n1       # main switching node (top after 270°)
        SW_V4.n2 -- GND              # bottom main terminal

        VPULSE.n1(+) -- SW_V4.n3    # control +
        SW_V4.n4 -- GND             # control -
        VPULSE.n2(-) -- GND

    No pin-name fallback, coordinate-based semantic inference, geometry sanity
    check, WireId verification, or automatic remapping is performed.
    """
    pg = _ground_pin_name(pulse_ground)
    cg = _ground_pin_name(control_ground)
    mg = _ground_pin_name(main_ground)

    wire_component_pins(
        circuit, winding, WINDING_RIGHT_PIN, resistor, RESISTOR_LEFT_PIN
    )
    wire_component_pins(
        circuit, resistor, RESISTOR_RIGHT_PIN, diode, DIODE_ANODE_PIN
    )
    wire_component_pins(
        circuit, resistor, RESISTOR_RIGHT_PIN, switch, SW_V4_MAIN_1_PIN,
        route="manhattan_y_first",
    )

    wire_component_pins(
        circuit, switch, SW_V4_MAIN_2_PIN, main_ground, mg,
        route="manhattan_y_first",
    )
    wire_component_pins(circuit, switch, SW_V4_CONTROL_MINUS_PIN, control_ground, cg)
    wire_component_pins(circuit, pulse, VPULSE_NEGATIVE_PIN, pulse_ground, pg)
    wire_component_pins(
        circuit, pulse, VPULSE_POSITIVE_PIN, switch, SW_V4_CONTROL_PLUS_PIN,
        route="manhattan_y_first",
    )


def connect_thin_film_scr_stage(
    circuit: Any,
    winding: Any,
    capacitor: Any,
    diode: Any,
    switch: Any,
    pulse: Any,
    *,
    timing_capacitor: Any,
    timing_resistor: Any,
    gate_switch: Any,
    gate_resistor: Any,
    gate_probe: Any,
    main_ground: Any,
    pulse_ground: Any,
    timing_ground: Any,
    gate_ground: Any,
    sense_ground: Any,
) -> None:
    """Connect a current-latched SCR and its position-triggered one-shot.

    The SW_I4 current input is a zero-volt branch. Join n2 to n3 so the
    anode and gate currents both flow into n3. Only n4 goes to ground.
    The RC network and the gate current limiter are outside the load loop.
    """
    def wire(a: Any, pin_a: str, b: Any, pin_b: str, *, vertical: bool = False) -> None:
        wire_component_pins(
            circuit, a, pin_a, b, pin_b,
            route="manhattan_y_first" if vertical else "manhattan_x_first",
        )

    def ground(component: Any, pin: str, reference: Any) -> None:
        wire(component, pin, reference, _ground_pin_name(reference))

    wire(capacitor, CAPACITOR_POSITIVE_PIN, winding, WINDING_LEFT_PIN, vertical=True)
    wire(winding, WINDING_RIGHT_PIN, diode, DIODE_ANODE_PIN)
    wire(diode, DIODE_CATHODE_PIN, switch, SW_I4_MAIN_1_PIN)
    ground(capacitor, CAPACITOR_NEGATIVE_PIN, main_ground)
    wire(switch, SW_I4_MAIN_2_PIN, gate_probe, AMMETER_NEGATIVE_PIN, vertical=True)
    wire(gate_probe, AMMETER_NEGATIVE_PIN, switch, SW_I4_SENSE_PLUS_PIN, vertical=True)
    ground(switch, SW_I4_SENSE_MINUS_PIN, sense_ground)

    # After the POS edge, the timer's control voltage decays from Vstep
    # to Vstep/e in R*C seconds, independently of the speed of the mover.
    wire(pulse, VPULSE_POSITIVE_PIN, timing_capacitor, CAPACITOR_POSITIVE_PIN)
    ground(pulse, VPULSE_NEGATIVE_PIN, pulse_ground)
    wire(timing_capacitor, CAPACITOR_POSITIVE_PIN, gate_switch, SW_V4_MAIN_1_PIN)
    wire(timing_capacitor, CAPACITOR_NEGATIVE_PIN, gate_switch, SW_V4_CONTROL_PLUS_PIN)
    wire(timing_capacitor, CAPACITOR_NEGATIVE_PIN, timing_resistor, RESISTOR_LEFT_PIN)
    ground(timing_resistor, RESISTOR_RIGHT_PIN, timing_ground)
    ground(gate_switch, SW_V4_CONTROL_MINUS_PIN, gate_ground)
    wire(gate_switch, SW_V4_MAIN_2_PIN, gate_resistor, RESISTOR_LEFT_PIN, vertical=True)
    wire(gate_resistor, RESISTOR_RIGHT_PIN, gate_probe, AMMETER_POSITIVE_PIN)


def connect_boost_cascade(circuit: Any, diode: Any, next_winding: Any) -> None:
    """Connect fixed DIODE n2 (cathode) directly to next-Winding n1."""
    wire_component_pins(
        circuit, diode, DIODE_CATHODE_PIN, next_winding, WINDING_LEFT_PIN
    )


def connect_odd_even_boost_cascade(
    circuit: Any, diode: Any, next_same_parity_capacitor: Any
) -> None:
    """Connect DIODE_i.n2 to the positive pin of storage capacitor i+2."""
    wire_component_pins(
        circuit,
        diode,
        DIODE_CATHODE_PIN,
        next_same_parity_capacitor,
        CAPACITOR_STAGE_NODE_PIN,
    )


def connect_last_diode_return(
    circuit: Any,
    diode: Any,
    resistor: Any,
    winding: Any,
    *,
    loop_clearance: float = 300.0,
) -> None:
    """Connect the final diode cathode through ``resistor`` to Winding.n1.

    The return from Res.n2 is routed above the resistor before travelling back
    to the winding.  This avoids drawing a same-height return wire through
    Res.n1, which would electrically short the new resistor in AEDT.
    """
    _connect_diode_return(
        circuit,
        diode,
        resistor,
        winding,
        WINDING_LEFT_PIN,
        loop_clearance=loop_clearance,
    )


def connect_diode_return_to_capacitor(
    circuit: Any,
    diode: Any,
    resistor: Any,
    capacitor: Any,
    *,
    loop_clearance: float = 300.0,
) -> None:
    """Connect a terminal diode through a resistor to a capacitor positive pin."""
    _connect_diode_return(
        circuit,
        diode,
        resistor,
        capacitor,
        CAPACITOR_STAGE_NODE_PIN,
        loop_clearance=loop_clearance,
    )


def _connect_diode_return(
    circuit: Any,
    diode: Any,
    resistor: Any,
    target: Any,
    target_pin: str,
    *,
    loop_clearance: float,
) -> None:
    """Wire a diode/resistor return without routing through either resistor pin."""
    wire_component_pins(
        circuit, diode, DIODE_CATHODE_PIN, resistor, RESISTOR_LEFT_PIN
    )
    a = _wire_endpoint_xy(circuit, resistor, RESISTOR_RIGHT_PIN)
    b = _wire_endpoint_xy(circuit, target, target_pin)
    loop_y = max(a[1], b[1]) + float(loop_clearance)
    _create_wire_points(
        circuit,
        [a, [a[0], loop_y], [b[0], loop_y], b],
        label=(
            f"{_component_name(resistor)}:{RESISTOR_RIGHT_PIN} -> "
            f"{_component_name(target)}:{target_pin}"
        ),
    )


def export_and_assign_external_circuit(
    maxwell_app: Any,
    circuit: Any,
    *,
    circuit_design: str,
    netlist_path: str | Path,
    expected_current_probes: Sequence[str] = (),
) -> Path:
    """Export Maxwell Circuit to ``.sph`` and assign it to the Maxwell design."""
    path = Path(netlist_path)
    if path.suffix.lower() != ".sph":
        path = path.with_suffix(".sph")
    path.parent.mkdir(parents=True, exist_ok=True)
    ok = circuit.export_netlist_from_schematic(output_file=str(path))
    if ok is False:
        raise MaxwellCircuitToolkitError(f"Failed to export Maxwell Circuit netlist: {path}")
    if not path.is_file() or path.stat().st_size == 0:
        raise MaxwellCircuitToolkitError(f"Maxwell Circuit export produced no netlist: {path}")
    prepare_external_circuit_netlist(path)
    _edit_external_circuit_checked(
        maxwell_app,
        netlist_file_path=str(path),
        schematic_design_name=circuit_design,
    )
    verify_external_circuit_branch_currents(
        maxwell_app, path, expected_sources=expected_current_probes
    )
    return path


_PROJECT_VAR_TOKEN = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
_PROJECT_VAR_DEFINITION = re.compile(
    r"^\s*\.(?:PARAM|EXPRESSION)\s+(\$[A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)


def prepare_external_circuit_netlist(netlist_path: str | Path) -> list[str]:
    """Keep circuit-used project definitions and their complete dependencies.

    Native export includes every project variable, including mechanical mass
    expressions. AEDT 2024 R2 splits a physical netlist line after 511 bytes;
    an unused long expression can consequently make the whole import fail.
    Remove only unreachable project definitions, never circuit records, and
    reject remaining overlong records instead of truncating their expressions.
    """
    path = Path(netlist_path)
    data = path.read_bytes().decode("utf-8-sig")
    records: list[str] = []
    for line in data.splitlines(keepends=True):
        if line.lstrip().startswith("+") and records:
            records[-1] += line
        else:
            records.append(line)

    definitions: dict[str, list[str]] = {}
    required: set[str] = set()
    has_external_definitions = False
    for record in records:
        if re.match(r"\s*\.(?:INCLUDE|INC|LIB)\b", record, re.IGNORECASE):
            has_external_definitions = True
        match = _PROJECT_VAR_DEFINITION.match(record)
        if match:
            definitions.setdefault(match.group(1).casefold(), []).append(record[match.end():])
        elif not record.lstrip().startswith(("*", ";")):
            required.update(token.casefold() for token in _PROJECT_VAR_TOKEN.findall(record))
    # External files can reference globals that never appear in this file.
    # Preserve them all rather than guess those unseen dependencies.
    if has_external_definitions:
        required.update(definitions)
    pending = list(required)
    while pending:
        name = pending.pop()
        for expression in definitions.get(name, []):
            for token in _PROJECT_VAR_TOKEN.findall(expression):
                dependency = token.casefold()
                if dependency not in required:
                    required.add(dependency)
                    pending.append(dependency)

    removed: list[str] = []
    kept: list[str] = []
    for record in records:
        match = _PROJECT_VAR_DEFINITION.match(record)
        if match and match.group(1).casefold() not in required:
            removed.append(match.group(1))
        else:
            kept.append(record)
    cleaned = "".join(kept)
    for line_number, line in enumerate(cleaned.splitlines(), start=1):
        if not line.lstrip().startswith(("*", ";")) and len(line.encode("utf-8")) > 510:
            match = _PROJECT_VAR_DEFINITION.match(line)
            label = match.group(1) if match else f"line {line_number}"
            raise MaxwellCircuitToolkitError(
                f"SPH record {label} is {len(line.encode('utf-8'))} bytes long; "
                "AEDT's external-circuit importer cannot safely read more than 510. "
                "Split this expression into shorter project variables before exporting."
            )
    if removed:
        path.write_bytes(cleaned.encode("utf-8"))
    return removed


def _external_circuit_error_messages(maxwell_app: Any) -> list[str]:
    """Read project-wide errors, including messages emitted by the Circuit design."""
    desktop = getattr(maxwell_app, "odesktop", None)
    if desktop is None:
        desktop = getattr(getattr(maxwell_app, "desktop_class", None), "odesktop", None)
    if desktop is None:
        return []
    try:
        return [str(message) for message in desktop.GetMessages(
            str(getattr(maxwell_app, "project_name", "")), "", 2
        ) or []]
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            "Could not check AEDT messages to confirm the External Circuit import."
        ) from exc


def _edit_external_circuit_checked(maxwell_app: Any, **kwargs: Any) -> None:
    """Reject native import errors even when PyAEDT unconditionally returns True."""
    before = Counter(_external_circuit_error_messages(maxwell_app))
    ok = maxwell_app.edit_external_circuit(**kwargs)
    new_errors: list[str] = []
    for message in _external_circuit_error_messages(maxwell_app):
        if before[message]:
            before[message] -= 1
        else:
            new_errors.append(message)
    if new_errors:
        raise MaxwellCircuitToolkitError(
            "AEDT rejected the External Circuit import or parameter update:\n"
            + "\n".join(new_errors)
        )
    if not ok:
        raise MaxwellCircuitToolkitError("Maxwell2d.edit_external_circuit() failed.")


def verify_external_circuit_branch_currents(
    maxwell_app: Any, netlist_path: str | Path, *, expected_sources: Sequence[str] = ()
) -> list[str]:
    """Require each SPH current probe to appear in Maxwell Results.

    Query the Maxwell model's ReportSetup, not the schematic and not cached
    solution traces. This also works before solving the transient setup.
    """
    text = Path(netlist_path).read_text(encoding="utf-8-sig")
    sources = set(expected_sources)
    for line in text.splitlines():
        if re.match(r"\s*\.PRINT\s+TRAN\s+PROBE\b", line, re.IGNORECASE):
            sources.update(re.findall(r"\bI\(\s*([^()\s]+)\s*\)", line, re.IGNORECASE))
    expected = [f"BranchCurrent({source})" for source in sorted(sources, key=natural_winding_key)]
    if not expected:
        return []
    solution = getattr(maxwell_app, "nominal_adaptive", None)
    if not solution:
        raise MaxwellCircuitToolkitError(
            "Cannot verify BranchCurrent in Maxwell Results: no transient analysis setup exists."
        )
    try:
        design = _script_object(maxwell_app, "_odesign", "odesign")
        report = design.GetModule("ReportSetup")
        quantities = list(report.GetAllQuantities(
            "Transient", "Rectangular Plot", solution, "", "BranchCurrent"
        ) or [])
    except Exception as exc:
        raise MaxwellCircuitToolkitError(
            "Could not query BranchCurrent from Maxwell Results after importing the SPH."
        ) from exc
    available = {str(quantity).casefold() for quantity in quantities}
    missing = [quantity for quantity in expected if quantity.casefold() not in available]
    if missing:
        raise MaxwellCircuitToolkitError(
            "External Circuit import is incomplete: Maxwell Results is missing "
            + ", ".join(missing)
            + "."
        )
    return expected


def project_variables_referenced_by_netlist(netlist_path: str | Path) -> list[str]:
    """Return project/global variable tokens referenced by an exported ``.sph``.

    Maxwell project variables are identified by their native leading ``$``.
    The function intentionally derives the parameter list from the exported
    circuit netlist itself rather than from accelerator-specific variable
    names, so the External Circuit Parameter Values update mirrors exactly the
    project-variable references that the circuit actually contains.
    """
    path = Path(netlist_path)
    if not path.is_file():
        raise FileNotFoundError(f"External Circuit netlist does not exist: {path}")
    data = path.read_text(encoding="utf-8", errors="replace")
    names = set(_PROJECT_VAR_TOKEN.findall(data))
    return sorted(names, key=natural_winding_key)


def mirror_external_circuit_project_variables(
    maxwell_app: Any,
    *,
    circuit_design: str,
    netlist_path: str | Path,
) -> dict[str, str]:
    """Map only independent project variables used by Maxwell Circuit to themselves.

    The exported ``.sph`` identifies which ``$...`` project variables are
    actually used by the Circuit design.  That set is intersected with
    PyAEDT's documented ``independent_project_variable_names``.  This is
    deliberate: dependent project variables such as a geometry-derived
    ``$coil_R_n`` may appear as tokens in the netlist but cannot be assigned in
    Edit External Circuit -> Parameter Values and must not be submitted.

    No fallback to all netlist tokens is performed.
    """
    referenced = project_variables_referenced_by_netlist(netlist_path)
    independent = set(get_independent_project_variable_names(maxwell_app))
    names = [name for name in referenced if name in independent]
    if not names:
        raise MaxwellCircuitToolkitError(
            "No independent Maxwell Circuit project/global variables were found "
            f"in {netlist_path}."
        )
    parameters = {name: name for name in names}
    _edit_external_circuit_checked(
        maxwell_app,
        netlist_file_path="",
        schematic_design_name=circuit_design,
        parameters=parameters,
    )
    return parameters


def refresh_external_circuit_project_variables(
    maxwell_app: Any,
    circuit: Any,
    *,
    circuit_design: str,
    netlist_path: str | Path,
    progress: Progress = None,
) -> tuple[Path, dict[str, str]]:
    """Export the selected existing Circuit, import it, then bind its parameters.

    The parameter list comes from this export, never from a prior ``.sph``.
    Only independent project variables that occur in the exported circuit are
    assigned to their names in Edit External Circuit -> Parameter Values.
    """
    _report(progress, f"正在导出 Maxwell Circuit Design {circuit_design}…")
    path = export_and_assign_external_circuit(
        maxwell_app, circuit, circuit_design=circuit_design, netlist_path=netlist_path
    )
    _report(progress, "已导入 External Circuit excitation，正在同步 Parameter Values…")
    mapping = mirror_external_circuit_project_variables(
        maxwell_app, circuit_design=circuit_design, netlist_path=path
    )
    verify_external_circuit_branch_currents(maxwell_app, path)
    return path, mapping


@dataclass(slots=True)
class AcceleratorCircuitResult:
    circuit: Any
    topology: str = TOPOLOGY_SINGLE_BOOST
    windings: list[Any] = field(default_factory=list)
    switches: list[Any] = field(default_factory=list)
    pulses: list[Any] = field(default_factory=list)
    vpwl_sources: list[Any] = field(default_factory=list)
    vpulse_sources: list[Any] = field(default_factory=list)
    diodes: list[Any] = field(default_factory=list)
    freewheel_diodes: list[Any] = field(default_factory=list)
    freewheel_current_probes: list[Any] = field(default_factory=list)
    resistors: list[Any] = field(default_factory=list)
    pulse_shunt_resistors: list[Any] = field(default_factory=list)
    storage_capacitors: list[Any] = field(default_factory=list)
    storage_esr_resistors: list[Any] = field(default_factory=list)
    return_resistors: list[Any] = field(default_factory=list)
    last_resistor: Any | None = None
    grounds: list[Any] = field(default_factory=list)
    switch_model: Any | None = None
    diode_model: Any | None = None
    created_variables: dict[str, str] = field(default_factory=dict)
    netlist_path: Path | None = None
    capacitor_voltage_probes: list[Any] = field(default_factory=list)
    control_voltage_probes: list[Any] = field(default_factory=list)
    gate_current_probes: list[Any] = field(default_factory=list)


@dataclass(slots=True)
class AcceleratorCircuitOptions:
    circuit_design: str = "AcceleratorExternalCircuit"
    topology: str = TOPOLOGY_SINGLE_BOOST
    switch_model_name: str = _DEFAULT_SWITCH["model_name"]
    diode_model_name: str = _DEFAULT_DIODE["model_name"]
    diode_model_parameters: dict[str, str] = field(
        default_factory=lambda: dict(_DEFAULT_DIODE_PARAMETERS)
    )
    von: str = _DEFAULT_SWITCH["Von"]
    voff: str = _DEFAULT_SWITCH["Voff"]
    ron: str = _DEFAULT_SWITCH["Ron"]
    roff: str = _DEFAULT_SWITCH["Roff"]
    v1: str = _DEFAULT_PULSE["V1"]
    v2: str = _DEFAULT_PULSE["V2"]
    tr: str = _DEFAULT_PULSE["Tr"]
    tf: str = _DEFAULT_PULSE["Tf"]
    period: str = _DEFAULT_PULSE["Period"]
    vpwl_fall_delta: str = _DEFAULT_PWL["fall_delta"]
    vpwl_end_position: str = _DEFAULT_PWL["end_position"]
    pulse_shunt_resistance: str = _DEFAULT_PULSE["shunt_resistance"]
    pos_on_prefix: str = _DEFAULT_PREFIXES["pos_on"]
    pos_dur_prefix: str = _DEFAULT_PREFIXES["pos_dur"]
    coil_resistance_prefix: str = _DEFAULT_PREFIXES["r_dc"]
    capacitance_prefix: str = _DEFAULT_PREFIXES["capacitance"]
    esr_prefix: str = _DEFAULT_PREFIXES["esr"]
    initial_voltage_variable: str = _DEFAULT_PREFIXES["initial_voltage"]
    last_resistance_variable: str = _DEFAULT_PREFIXES["last_resistance"]
    fallback_capacitance: str = _DEFAULT_INITIAL["capacitance"]
    fallback_initial_voltage: str = _DEFAULT_INITIAL["initial_voltage"]
    fallback_esr: str = _DEFAULT_INITIAL["esr"]
    fallback_last_resistance: str = _DEFAULT_INITIAL["last_resistance"]
    fallback_pos_on: str = _DEFAULT_INITIAL["pos_on"]
    fallback_pos_dur: str = _DEFAULT_INITIAL["pos_dur"]
    first_stage_position_on: str = "-1000mm"
    projectile_initial_z_variable: str = PROJECTILE_INITIAL_Z_VARIABLE
    fallback_projectile_initial_z: str = PROJECTILE_INITIAL_Z_DEFAULT
    scr_gate_width_us: float = SCR_GATE_WIDTH_US
    scr_freewheel: bool = True
    delete_existing_circuit: bool = True
    initial_position_mode: str = INITIAL_POSITION_ABSOLUTE
    coil_length_prefix: str = _DEFAULT_PREFIXES["length"]


def _validate_stage_indices(stage_indices: Sequence[int], *, topology: str) -> None:
    if len(set(stage_indices)) != len(stage_indices):
        raise MaxwellCircuitToolkitError(
            f"Winding stage numbers are not unique: {list(stage_indices)!r}"
        )
    if topology in TOPOLOGY_DEFINITIONS:
        expected = list(range(1, len(stage_indices) + 1))
        if list(stage_indices) != expected:
            raise MaxwellCircuitToolkitError(
                "电路拓扑要求 Winding 编号连续且从 1 开始；"
                f"检测到 {list(stage_indices)!r}，期望 {expected!r}."
            )
    if topology == TOPOLOGY_ODD_EVEN_BOOST and len(stage_indices) < 2:
        raise MaxwellCircuitToolkitError(
            "奇偶Boost至少需要 2 个连续 Winding，才能同时建立奇数链和偶数链。"
        )


def _voltage_property(value: Scalar) -> str:
    """Return a voltage property without adding unit constants."""
    try:
        return normalize_aedt_scalar(value, "voltage")
    except (TypeError, ValueError):
        expression = str(value).strip()
        if "$" not in expression:
            raise
        return expression


def _position_property(value: Scalar) -> str:
    """Return a position property without adding unit constants."""
    try:
        return normalize_aedt_scalar(value, "length")
    except (TypeError, ValueError):
        expression = str(value).strip()
        if "$" not in expression:
            raise
        return expression


def _vpulse_td_expression(stage_index: int, opt: AcceleratorCircuitOptions) -> str:
    base = f"${opt.pos_on_prefix}_{stage_index}"
    if stage_index == 1:
        return base
    offset = initial_position_expression(
        opt.initial_position_mode, opt.coil_length_prefix, opt.projectile_initial_z_variable
    )
    return f"{base}-{offset}"


def _place_boost_topology(
    circuit: Any,
    windings: Sequence[Any],
    stage_indices: Sequence[int],
    opt: AcceleratorCircuitOptions,
    progress: Progress,
) -> AcceleratorCircuitResult:
    """Place and wire the selected single-path or odd/even Boost topology."""
    # AEDT schematic Y increases upward. Keep Winding/R/DIODE on the upper
    # rail, the switch plus default-vertical VPULSE below it, and grounds lower still.
    # Compact layout: preserve the validated relative arrangement while
    # shortening local leads and stage pitch further for dense multi-stage schematics.
    rail_y = 2400
    control_y = 1800
    ground_y = 1250
    storage_cap_y = 2050
    storage_esr_y = 1500
    storage_ground_y = 950
    parity_row_offset = 3600
    model_y = 3400 + (
        parity_row_offset if opt.topology == TOPOLOGY_ODD_EVEN_BOOST else 0
    )
    # Reserve room for the capacitor and its vertical freewheel branch.
    # At 2400 mil, the old branch crossed the preceding switching node.
    stage_pitch = 3200
    winding_x0 = 750
    resistor_dx = 550
    switch_dx = 1050
    pulse_dx = 450
    diode_dx = 1550
    storage_branch_dx = -450

    switch_model = create_voltage_switch_model(
        circuit,
        name=opt.switch_model_name,
        ron=opt.ron,
        roff=opt.roff,
        von=_voltage_property(opt.von),
        voff=_voltage_property(opt.voff),
        location=[950, model_y],
    )
    diode_model = create_diode_model(
        circuit,
        name=opt.diode_model_name,
        parameters=opt.diode_model_parameters,
        location=[2300, model_y],
    )

    switches: list[Any] = []
    pulses: list[Any] = []
    diodes: list[Any] = []
    freewheel_diodes: list[Any] = []
    freewheel_current_probes: list[Any] = []
    resistors: list[Any] = []
    pulse_shunts: list[Any] = []
    storage_capacitors: list[Any] = []
    storage_esr_resistors: list[Any] = []
    grounds: list[Any] = []
    stage_layout: dict[int, tuple[float, float]] = {}

    for row_number, (stage_i, winding) in enumerate(zip(stage_indices, windings), start=1):
        _report(
            progress,
            f"正在建立{topology_display_name(opt.topology)}第 {stage_i} 级"
            f"（{row_number}/{len(windings)}）…",
        )
        if opt.topology == TOPOLOGY_ODD_EVEN_BOOST:
            # Lay out both electrical chains as separate rows. Odd stages are
            # on the upper row, even stages on the lower row; within each row
            # consecutive same-parity stages are adjacent on the schematic.
            chain_position = (stage_i - 1) // 2
            row_offset = parity_row_offset if stage_i % 2 else 0
        else:
            chain_position = row_number - 1
            row_offset = 0
        winding_x = winding_x0 + chain_position * stage_pitch
        stage_rail_y = rail_y + row_offset
        stage_layout[stage_i] = (winding_x, stage_rail_y)
        try:
            winding.location = [winding_x, stage_rail_y]
        except Exception:
            pass

        resistor = create_coil_series_resistor(
            circuit,
            name=f"R_coil_{stage_i}",
            value=f"${opt.coil_resistance_prefix}_{stage_i}",
            location=[winding_x + resistor_dx, stage_rail_y],
            angle=0,
        )
        switch = create_voltage_controlled_switch(
            circuit,
            name=f"SW_{stage_i}",
            model_name=opt.switch_model_name,
            location=[winding_x + switch_dx, control_y + row_offset],
            angle=0,
        )
        # The pin survey confirms that VPWL and VPULSE at 0 degrees both use
        # n1 as the upper positive pin and n2 as the lower negative pin.
        if stage_i == 1:
            pulse = create_position_vpwl(
                circuit,
                name="VPWL_1",
                points=(
                    (f"${opt.pos_on_prefix}_1", _voltage_property(opt.v2)),
                    (f"${opt.pos_dur_prefix}_1", _voltage_property(opt.v2)),
                    (
                        f"${opt.pos_dur_prefix}_1+"
                        f"{normalize_aedt_scalar(opt.vpwl_fall_delta, 'length')}",
                        _voltage_property(opt.v1),
                    ),
                    (_position_property(opt.vpwl_end_position), _voltage_property(opt.v1)),
                ),
                location=[winding_x + pulse_dx, control_y + row_offset],
                angle=0,
            )
        else:
            pulse = create_position_vpulse(
                circuit,
                name=f"VPULSE_{stage_i}",
                td=_vpulse_td_expression(stage_i, opt),
                pw=f"${opt.pos_dur_prefix}_{stage_i}",
                period=_position_property(opt.period),
                v1=_voltage_property(opt.v1),
                v2=_voltage_property(opt.v2),
                tr=opt.tr,
                tf=opt.tf,
                location=[winding_x + pulse_dx, control_y + row_offset],
                angle=0,
            )
        pulse_shunt = create_vpulse_shunt_resistor(
            circuit,
            name=f"R_VPULSE_{stage_i}",
            value=opt.pulse_shunt_resistance,
            location=[winding_x + pulse_dx - 350, control_y + row_offset],
            angle=0,
        )
        connect_resistor_across_vpulse(circuit, pulse, pulse_shunt)
        diode = create_diode(
            circuit,
            name=f"DIODE_{stage_i}",
            model_name=opt.diode_model_name,
            location=[winding_x + diode_dx, stage_rail_y],
            angle=0,
        )

        # Cap rotates 270 degrees: n1 (+) faces the winding, n2 (-) the ESR.
        # ESR rotates 90 degrees: n2 faces Cap, n1 faces ground.
        vinit_ref = str(opt.initial_voltage_variable).strip()
        if not vinit_ref.startswith("$"):
            vinit_ref = "$" + vinit_ref
        storage_capacitor = create_storage_capacitor(
            circuit,
            name=f"C_storage_{stage_i}",
            capacitance=f"${opt.capacitance_prefix}_{stage_i}",
            initial_voltage=vinit_ref,
            location=[winding_x + storage_branch_dx, storage_cap_y + row_offset],
            angle=0,
        )
        freewheel_diode = create_diode(
            circuit,
            name=f"D_Fw_{stage_i}",
            model_name=opt.diode_model_name,
            location=[winding_x + storage_branch_dx + 350, storage_cap_y + row_offset],
            angle=90,
        )
        # Use the final orientation at creation: a temporary horizontal diode
        # would touch R_VPULSE.n2, and AEDT preserves that accidental connection
        # when rotating the symbol afterward.
        freewheel_current_probe = create_ammeter(
            circuit,
            name=f"Fw_{stage_i}",
            location=[
                winding_x + storage_branch_dx + 350,
                storage_esr_y + row_offset,
            ],
            angle=180,
        )
        # Positive n1 faces ground below; negative n2 faces the diode above.
        freewheel_ground = create_ground(
            circuit,
            location=[
                winding_x + storage_branch_dx + 350,
                storage_ground_y + row_offset,
            ],
            angle=0,
        )
        connect_capacitor_freewheel_branch(
            circuit, storage_capacitor, freewheel_diode, freewheel_current_probe,
            freewheel_ground,
        )
        storage_esr = create_storage_esr_resistor(
            circuit,
            name=f"R_ESR_{stage_i}",
            value=f"${opt.esr_prefix}_{stage_i}",
            location=[winding_x + storage_branch_dx, storage_esr_y + row_offset],
            angle=0,
        )
        storage_ground = create_ground(
            circuit,
            location=[winding_x + storage_branch_dx, storage_ground_y + row_offset],
            angle=0,
        )
        connect_storage_capacitor_branch(
            circuit, winding, storage_capacitor, storage_esr, storage_ground
        )

        sw_n2_xy = _native_pin_xy_in_schematic_units(
            circuit, switch, SW_V4_MAIN_2_PIN
        )
        sw_control_minus_xy = _native_pin_xy_in_schematic_units(
            circuit, switch, SW_V4_CONTROL_MINUS_PIN
        )
        pulse_minus_xy = _native_pin_xy_in_schematic_units(
            circuit, pulse, VPULSE_NEGATIVE_PIN
        )

        # Ground placement is purely geometric. Electrical pin identities are
        # fixed constants and are never inferred from these coordinates.
        ground_side_offset = 140
        pulse_ground = create_ground(
            circuit, location=[pulse_minus_xy[0], ground_y + row_offset], angle=0
        )
        control_ground = create_ground(
            circuit,
            location=[sw_control_minus_xy[0] - ground_side_offset, ground_y + row_offset],
            angle=0,
        )
        main_ground = create_ground(
            circuit,
            location=[sw_n2_xy[0] + ground_side_offset, ground_y + row_offset],
            angle=0,
        )

        connect_single_boost_stage(
            circuit,
            winding,
            resistor,
            switch,
            pulse,
            diode,
            pulse_ground,
            control_ground,
            main_ground,
        )
        switches.append(switch)
        pulses.append(pulse)
        diodes.append(diode)
        resistors.append(resistor)
        pulse_shunts.append(pulse_shunt)
        storage_capacitors.append(storage_capacitor)
        freewheel_diodes.append(freewheel_diode)
        freewheel_current_probes.append(freewheel_current_probe)
        storage_esr_resistors.append(storage_esr)
        grounds.extend([
            pulse_ground, control_ground, main_ground, storage_ground,
            freewheel_ground,
        ])

    if opt.topology == TOPOLOGY_SINGLE_BOOST:
        # DIODE_n.n2 feeds Winding_(n+1).n1, which is also that stage's
        # storage-capacitor positive node.
        for diode, next_winding in zip(diodes[:-1], windings[1:]):
            connect_boost_cascade(circuit, diode, next_winding)
    elif opt.topology == TOPOLOGY_ODD_EVEN_BOOST:
        # Split the cascade into odd and even chains:
        # DIODE_i.n2 -> C_(i+2).positive for every existing i+2 stage.
        for diode, next_capacitor in zip(diodes[:-2], storage_capacitors[2:]):
            connect_odd_even_boost_cascade(circuit, diode, next_capacitor)
    else:  # topology_display_name() validates before placement; defensive only.
        raise ValueError(f"Unsupported circuit topology: {opt.topology!r}")

    last_variable = str(opt.last_resistance_variable).strip()
    if not last_variable.startswith("$"):
        last_variable = "$" + last_variable
    return_resistors: list[Any] = []
    if opt.topology == TOPOLOGY_SINGLE_BOOST:
        last_stage = stage_indices[-1]
        last_winding_x, last_rail_y = stage_layout[last_stage]
        resistor = create_resistor(
            circuit,
            name="R_last",
            value=last_variable,
            location=[last_winding_x + diode_dx + 600, last_rail_y + 450],
            angle=0,
        )
        connect_last_diode_return(
            circuit, diodes[-1], resistor, windings[-1]
        )
        return_resistors.append(resistor)
    else:
        # Close both parity chains independently. For each chain, its terminal
        # diode returns through an Rlast-valued resistor to the positive pin of
        # that same terminal stage's storage capacitor.
        stage_position = {stage: pos for pos, stage in enumerate(stage_indices)}
        parity_terminals: list[tuple[int, str]] = []
        for parity, label in ((1, "odd"), (0, "even")):
            chain = [stage for stage in stage_indices if stage % 2 == parity]
            parity_terminals.append((chain[-1], label))
        for terminal_stage, label in sorted(parity_terminals):
            terminal_pos = stage_position[terminal_stage]
            terminal_x, terminal_rail_y = stage_layout[terminal_stage]
            resistor = create_resistor(
                circuit,
                name=f"R_last_{label}",
                value=last_variable,
                location=[terminal_x + diode_dx + 600, terminal_rail_y + 450],
                angle=0,
            )
            connect_diode_return_to_capacitor(
                circuit,
                diodes[terminal_pos],
                resistor,
                storage_capacitors[terminal_pos],
            )
            return_resistors.append(resistor)

    return AcceleratorCircuitResult(
        circuit=circuit, topology=opt.topology, windings=list(windings),
        switches=switches, pulses=pulses, vpwl_sources=pulses[:1], vpulse_sources=pulses[1:],
        diodes=diodes, freewheel_diodes=freewheel_diodes,
        freewheel_current_probes=freewheel_current_probes,
        resistors=resistors, pulse_shunt_resistors=pulse_shunts,
        storage_capacitors=storage_capacitors, storage_esr_resistors=storage_esr_resistors,
        return_resistors=return_resistors, last_resistor=return_resistors[-1] if return_resistors else None,
        grounds=grounds, switch_model=switch_model, diode_model=diode_model,
    )


def _place_thin_film_scr_topology(
    circuit: Any,
    windings: Sequence[Any],
    stage_indices: Sequence[int],
    opt: AcceleratorCircuitOptions,
    progress: Progress,
) -> AcceleratorCircuitResult:
    """Build independent SW_I4 stages with timed gates and optional diode returns."""
    result = AcceleratorCircuitResult(circuit=circuit, topology=opt.topology, windings=list(windings))
    result.switch_model = create_current_switch_model(
        circuit, name=opt.switch_model_name, ron=opt.ron, roff=opt.roff,
        ion="20A", ioff="0.1A", location=[4200, 5600],
    )
    result.diode_model = create_diode_model(
        circuit, name=opt.diode_model_name, parameters=opt.diode_model_parameters,
        location=[6100, 5600],
    )
    # The auxiliary switch forms a rectangular gate current. With 1 kohm
    # timing resistance, a capacitance of N nF gives a nominal width of N us.
    timer_model = "ScrGateTimer"
    create_voltage_switch_model(
        circuit, name=timer_model, ron="0.001ohm", roff="1e9ohm",
        von="20V", voff=f"{30 / math.e:.12g}V", location=[700, 5600],
    )
    timing_c = f"{float(opt.scr_gate_width_us):.12g}nF"
    vinit_ref = "$" + str(opt.initial_voltage_variable).strip().lstrip("$")
    for row, (i, winding) in enumerate(zip(stage_indices, windings)):
        _report(progress, f"正在建立{topology_display_name(opt.topology)}第 {i} 级（{row+1}/{len(windings)}）…")
        dx = row * 7500
        winding.location = [dx + 5400, 4300]
        cap = create_storage_capacitor(
            circuit, name=f"C_film_{i}", capacitance=f"${opt.capacitance_prefix}_{i}",
            initial_voltage=vinit_ref, location=[dx + 4000, 3500],
        )
        diode = create_diode(
            circuit, name=f"DIODE_{i}", model_name=opt.diode_model_name,
            location=[dx + 6300, 4300],
        )
        switch = create_current_controlled_switch(
            circuit, name=f"SW_{i}", model_name=opt.switch_model_name,
            location=[dx + 7000, 3200],
        )
        if opt.scr_freewheel:
            fw = create_diode(
                circuit, name=f"D_Fw_{i}", model_name=opt.diode_model_name,
                location=[dx + 4600, 3500], angle=90,
            )
            fw_probe = create_ammeter(
                circuit, name=f"Fw_{i}", location=[dx + 4600, 3000], angle=180,
            )
            g_fw = create_ground(circuit, location=[dx + 4600, 2600])
            connect_capacitor_freewheel_branch(circuit, cap, fw, fw_probe, g_fw)
            result.freewheel_diodes.append(fw)
            result.freewheel_current_probes.append(fw_probe)
            result.grounds.append(g_fw)

        # Maxwell POS uses distance for *all* pulse parameters. Use only
        # the leading edge here. The RC timer sets the gate width in time.
        pulse = create_position_vpulse(
            circuit, name=f"VPULSE_{i}", td=_vpulse_td_expression(i, opt),
            v1="0V", v2="30V", tr="0", tf="0", pw="1e8mm", period="1e9mm",
            location=[dx + 600, 3700],
        )
        timing_cap = create_storage_capacitor(
            circuit, name=f"C_Timer_{i}", capacitance=timing_c, initial_voltage="0V",
            location=[dx + 1400, 3700],
        )
        timing_res = create_resistor(
            circuit, name=f"Timer_{i}", value="1000ohm", location=[dx + 1400, 2900], angle=270,
        )
        gate_switch = create_voltage_controlled_switch(
            circuit, name=f"GateSwitch_{i}", model_name=timer_model, location=[dx + 2400, 3500],
        )
        # 30 V / (0.999 ohm + 1 mohm) gives 30 A at the ideal sense port.
        gate_res = create_resistor(
            circuit, name=f"Gate_{i}", value="0.999ohm", location=[dx + 3300, 2200],
        )
        gate_probe = create_ammeter(circuit, name=f"Gate_{i}", location=[dx + 5300, 2200])
        rotate_ccw_once(circuit, gate_probe)
        grounds = [
            create_ground(circuit, location=[dx + x, y])
            for x, y in ((600, 2300), (1400, 2300), (2000, 2300),
                         (4000, 2600), (6600, 2400))
        ]
        g_pulse, g_timing, g_gate, g_main, g_sense = grounds
        connect_thin_film_scr_stage(
            circuit, winding, cap, diode, switch, pulse,
            timing_capacitor=timing_cap, timing_resistor=timing_res,
            gate_switch=gate_switch, gate_resistor=gate_res, gate_probe=gate_probe,
            pulse_ground=g_pulse, timing_ground=g_timing, gate_ground=g_gate,
            main_ground=g_main, sense_ground=g_sense,
        )
        result.switches.append(switch)
        result.pulses.append(pulse)
        result.vpulse_sources.append(pulse)
        result.diodes.append(diode)
        result.storage_capacitors.append(cap)
        result.gate_current_probes.append(gate_probe)
        result.grounds.extend(grounds)

    return result


def build_accelerator_external_circuit(
    maxwell_app: Any,
    *,
    options: AcceleratorCircuitOptions | None = None,
    netlist_path: str | Path | None = None,
    progress: Progress = None,
) -> AcceleratorCircuitResult:
    """Build one supported accelerator external-circuit topology and assign it.

    ``options.topology`` selects either Boost variant or the isolated
    thin-film-capacitor and simulated-SCR topology.
    """
    opt = options or AcceleratorCircuitOptions()
    topology_display_name(opt.topology)  # validate early
    if opt.topology == TOPOLOGY_FILM_CAPACITOR_SCR:
        width = float(opt.scr_gate_width_us)
        if not math.isfinite(width) or width <= 0:
            raise ValueError("SCR 门极脉宽必须为正的有限微秒数。")
        if "scrgatetimer" in {opt.switch_model_name.casefold(), opt.diode_model_name.casefold()}:
            raise ValueError("ScrGateTimer 为 SCR 门极定时模型的保留名称。")
    initial_variables = ensure_initial_position_variables(
        maxwell_app,
        mode=opt.initial_position_mode,
        coil_length_prefix=opt.coil_length_prefix,
        variable_name=opt.projectile_initial_z_variable,
        fallback_value=opt.fallback_projectile_initial_z,
    )

    _report(progress, "正在由 External Windings 创建 Maxwell Circuit Design…")
    circuit = create_external_circuit_design(
        maxwell_app,
        opt.circuit_design,
        delete_existing=opt.delete_existing_circuit,
    )
    circuit.modeler.schematic_units = "mil"

    windings = get_winding_components(circuit)
    if not windings:
        raise MaxwellCircuitToolkitError(
            "Create Circuit succeeded but no Winding components were found. "
            "Confirm Maxwell windings are Type=External."
        )

    stage_indices: list[int] = []
    for fallback_i, winding in enumerate(windings, start=1):
        parsed = winding_stage_index(_component_name(winding))
        stage_indices.append(parsed if parsed is not None else fallback_i)
    _validate_stage_indices(stage_indices, topology=opt.topology)

    _report(progress, f"检测到 {len(windings)} 个 External Winding，正在创建位置变量…")
    created_variables = ensure_position_variables_for_indices(
        maxwell_app,
        stage_indices,
        pos_on_prefix=opt.pos_on_prefix,
        pos_dur_prefix=opt.pos_dur_prefix,
        fallback_on=opt.fallback_pos_on,
        fallback_duration=opt.fallback_pos_dur,
        verify=True,
    )
    first_position_name = f"${opt.pos_on_prefix}_1"
    first_position_value = normalize_aedt_scalar(opt.first_stage_position_on, "length")
    set_global_variables_low_level(
        maxwell_app,
        {first_position_name: first_position_value},
        overwrite_existing=True,
        verify=True,
    )
    created_variables[first_position_name] = first_position_value
    created_variables.update(initial_variables)

    _report(progress, f"正在生成拓扑：{topology_display_name(opt.topology)}…")
    created_storage = ensure_storage_capacitor_variables_for_indices(
        maxwell_app,
        stage_indices,
        capacitance_prefix=opt.capacitance_prefix,
        initial_voltage_variable=opt.initial_voltage_variable,
        fallback_capacitance=opt.fallback_capacitance,
        fallback_initial_voltage=opt.fallback_initial_voltage,
        verify=True,
    )
    created_variables.update(created_storage)
    if opt.topology == TOPOLOGY_FILM_CAPACITOR_SCR:
        placement = _place_thin_film_scr_topology
    else:
        existing_vars = set(get_project_variable_names(maxwell_app))
        missing_r = [
            f"${opt.coil_resistance_prefix}_{i}"
            for i in stage_indices
            if f"${opt.coil_resistance_prefix}_{i}" not in existing_vars
        ]
        if missing_r:
            raise MaxwellCircuitToolkitError(
                "Missing coil resistance project variables required by Boost: "
                + ", ".join(missing_r)
            )
        created_variables.update(
            ensure_esr_variables_for_indices(
                maxwell_app,
                stage_indices,
                esr_prefix=opt.esr_prefix,
                fallback_esr=opt.fallback_esr,
                verify=True,
            )
        )
        created_variables.update(
            ensure_last_resistance_variable(
                maxwell_app,
                variable_name=opt.last_resistance_variable,
                fallback_value=opt.fallback_last_resistance,
                verify=True,
            )
        )
        placement = _place_boost_topology
    required_variables = [
        *(f"${opt.pos_on_prefix}_{i}" for i in stage_indices),
        *(f"${opt.pos_dur_prefix}_{i}" for i in stage_indices),
        *(f"${opt.capacitance_prefix}_{i}" for i in stage_indices),
        "$" + str(opt.initial_voltage_variable).lstrip("$"),
        "$" + str(opt.projectile_initial_z_variable).lstrip("$"),
    ]
    if opt.topology != TOPOLOGY_FILM_CAPACITOR_SCR:
        required_variables.extend(
            [
                *(f"${opt.coil_resistance_prefix}_{i}" for i in stage_indices),
                *(f"${opt.esr_prefix}_{i}" for i in stage_indices),
                "$" + str(opt.last_resistance_variable).lstrip("$"),
            ]
        )
    verify_aedt_supported_real_variables(maxwell_app, required_variables)
    result = placement(circuit, windings, stage_indices, opt, progress)
    result.created_variables = created_variables

    _report(progress, "正在添加各级 VC_n 和 CTRL_n 电压探针…")
    for index, capacitor, source in zip(stage_indices, result.storage_capacitors, result.pulses):
        vc, ctrl = _add_stage_voltage_probes(circuit, index, capacitor, source)
        result.capacitor_voltage_probes.append(vc)
        result.control_voltage_probes.append(ctrl)

    if netlist_path is None:
        project_file = Path(str(getattr(maxwell_app, "project_file", "external_circuit.aedt")))
        netlist_path = project_file.with_name(
            f"{project_file.stem}_{opt.circuit_design}.sph"
        )

    _report(progress, "正在导出 .sph 并回写 Edit External Circuit…")
    probes = []
    if opt.topology != TOPOLOGY_FILM_CAPACITOR_SCR or opt.scr_freewheel:
        probes.extend(f"VFw_{index}" for index in stage_indices)
    if opt.topology == TOPOLOGY_FILM_CAPACITOR_SCR:
        probes.extend(f"VGate_{index}" for index in stage_indices)
    result.netlist_path = export_and_assign_external_circuit(
        maxwell_app, circuit, circuit_design=opt.circuit_design,
        netlist_path=netlist_path, expected_current_probes=probes,
    )

    try:
        maxwell_app.save_project()
    except TypeError:
        maxwell_app.save_project(str(getattr(maxwell_app, "project_file", "")))

    return result
