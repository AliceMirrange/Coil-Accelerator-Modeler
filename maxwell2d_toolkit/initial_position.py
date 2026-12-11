"""Shared initial-position expressions for geometry, Circuit, and Optimetrics."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .si import normalize_aedt_scalar, verify_aedt_supported_real_variables

INITIAL_POSITION_ABSOLUTE = "absolute"
INITIAL_POSITION_NORMALIZED = "normalized"
PROJECTILE_INITIAL_Z_VARIABLE = "$proj_initZ"
PROJECTILE_INITIAL_Z_DEFAULT = "0"
PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE = "$proj_initZ_Norm"
PROJECTILE_INITIAL_Z_NORMALIZED_DEFAULT = "0"


def validate_initial_position_mode(mode: str) -> str:
    if mode not in {INITIAL_POSITION_ABSOLUTE, INITIAL_POSITION_NORMALIZED}:
        raise ValueError(f"Unsupported initial-position mode: {mode!r}")
    return mode


def _existing_name(variables: Mapping[str, Any], name: str) -> str:
    """AEDT variable names are case-insensitive, but Python dictionary keys are not."""
    return next((key for key in variables if key.casefold() == name.casefold()), name)


def initial_position_variable(mode: str, variables: Mapping[str, Any] | None = None) -> str:
    validate_initial_position_mode(mode)
    name = (
        PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE
        if mode == INITIAL_POSITION_NORMALIZED
        else PROJECTILE_INITIAL_Z_VARIABLE
    )
    return _existing_name(variables or {}, name)


def initial_position_default(mode: str) -> str:
    validate_initial_position_mode(mode)
    return (
        PROJECTILE_INITIAL_Z_NORMALIZED_DEFAULT
        if mode == INITIAL_POSITION_NORMALIZED
        else PROJECTILE_INITIAL_Z_DEFAULT
    )


def initial_position_expression(
    mode: str = INITIAL_POSITION_ABSOLUTE,
    coil_length_prefix: str = "coil_Len",
    absolute_variable: str = PROJECTILE_INITIAL_Z_VARIABLE,
) -> str:
    validate_initial_position_mode(mode)
    if mode == INITIAL_POSITION_NORMALIZED:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", coil_length_prefix):
            raise ValueError(f"Invalid coil length prefix: {coil_length_prefix!r}")
    name = str(absolute_variable).strip()
    if not re.fullmatch(r"\$?[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"Invalid initial-position variable: {absolute_variable!r}")
    return name if name.startswith("$") else "$" + name


def initial_position_variables(
    mode: str = INITIAL_POSITION_ABSOLUTE,
    coil_length_prefix: str = "coil_Len",
    absolute_variable: str = PROJECTILE_INITIAL_Z_VARIABLE,
    absolute_default: str = PROJECTILE_INITIAL_Z_DEFAULT,
) -> dict[str, str]:
    """Define the ratio before the effective offset that may depend on it."""
    name = initial_position_expression(mode, coil_length_prefix, absolute_variable)
    if name.casefold() == PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE.casefold():
        raise ValueError("The effective offset and normalized ratio must use different variables.")
    value = (
        f"{PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE}*${coil_length_prefix}_1"
        if mode == INITIAL_POSITION_NORMALIZED
        else normalize_aedt_scalar(absolute_default, "length")
    )
    return {
        PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE: PROJECTILE_INITIAL_Z_NORMALIZED_DEFAULT,
        name: value,
    }


def initial_position_updates(
    app: Any,
    mode: str = INITIAL_POSITION_ABSOLUTE,
    coil_length_prefix: str = "coil_Len",
    absolute_variable: str = PROJECTILE_INITIAL_Z_VARIABLE,
    absolute_default: str = PROJECTILE_INITIAL_Z_DEFAULT,
) -> dict[str, str]:
    """Preserve explicit values and synchronize the effective offset's mode."""
    defaults = initial_position_variables(mode, coil_length_prefix, absolute_variable, absolute_default)
    available = app.variable_manager.variables
    ratio = _existing_name(available, PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE)
    name = _existing_name(available, initial_position_expression(mode, coil_length_prefix, absolute_variable))
    updates = {ratio: defaults[PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE]}
    length = _existing_name(available, f"${coil_length_prefix}_1")
    updates[name] = (
        f"{ratio}*{length}" if mode == INITIAL_POSITION_NORMALIZED
        else defaults[initial_position_expression(mode, coil_length_prefix, absolute_variable)]
    )
    if mode == INITIAL_POSITION_NORMALIZED:
        validate_normalized_initial_position(app, coil_length_prefix, allow_missing_ratio=True)
    if ratio in available:
        del updates[ratio]
    if mode == INITIAL_POSITION_ABSOLUTE and name in available:
        expression = str(getattr(available[name], "expression", ""))
        if not re.search(re.escape(ratio) + r"\b", expression, re.IGNORECASE):
            del updates[name]
    return updates


def projectile_move_vector(mode: str = INITIAL_POSITION_ABSOLUTE, coil_length_prefix: str = "coil_Len") -> str:
    return "0,0," + initial_position_expression(mode, coil_length_prefix)


def projectile_move_reminder(mode: str = INITIAL_POSITION_ABSOLUTE, coil_length_prefix: str = "coil_Len") -> str:
    return "在绘制完动子后，沿Z+方向执行Move操作，Moving Vector为(" + projectile_move_vector(mode, coil_length_prefix) + ")"


def validate_normalized_initial_position(
    app: Any, coil_length_prefix: str = "coil_Len", *, allow_missing_ratio: bool = False
) -> None:
    """Reject invalid ratios before writing a circuit or an optimization setup."""
    initial_position_expression(INITIAL_POSITION_NORMALIZED, coil_length_prefix)
    available = app.variable_manager.variables
    ratio = _existing_name(available, PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE)
    length = _existing_name(available, f"${coil_length_prefix}_1")
    names = [length]
    if not allow_missing_ratio or ratio in app.variable_manager.variables:
        names.append(ratio)
    values = verify_aedt_supported_real_variables(app, names)
    if ratio in values:
        if str(getattr(app.variable_manager.variables[ratio], "units", "") or "").strip():
            raise ValueError(f"{ratio} must be dimensionless (no units).")
        if not 0.0 <= values[ratio] <= 1.0:
            raise ValueError(f"{ratio} must be between 0 and 1 (inclusive).")
    if values[length] <= 0.0:
        raise ValueError(f"First coil length must be positive: {length}.")
