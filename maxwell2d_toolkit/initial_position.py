"""Shared initial-position expressions for geometry, Circuit, and Optimetrics."""

from __future__ import annotations

import re
from typing import Any

from .si import verify_aedt_supported_real_variables

INITIAL_POSITION_ABSOLUTE = "absolute"
INITIAL_POSITION_NORMALIZED = "normalized"
PROJECTILE_INITIAL_Z_VARIABLE = "$proj_initZ"
PROJECTILE_INITIAL_Z_DEFAULT = "0mm"
PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE = "$proj_initZ_Norm"
PROJECTILE_INITIAL_Z_NORMALIZED_DEFAULT = "0"


def validate_initial_position_mode(mode: str) -> str:
    if mode not in {INITIAL_POSITION_ABSOLUTE, INITIAL_POSITION_NORMALIZED}:
        raise ValueError(f"Unsupported initial-position mode: {mode!r}")
    return mode


def initial_position_variable(mode: str) -> str:
    validate_initial_position_mode(mode)
    return (
        PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE
        if mode == INITIAL_POSITION_NORMALIZED
        else PROJECTILE_INITIAL_Z_VARIABLE
    )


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
        return f"{PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE}*${coil_length_prefix}_1"
    name = str(absolute_variable).strip()
    if not re.fullmatch(r"\$?[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"Invalid initial-position variable: {absolute_variable!r}")
    return name if name.startswith("$") else "$" + name


def projectile_move_vector(mode: str = INITIAL_POSITION_ABSOLUTE, coil_length_prefix: str = "coil_Len") -> str:
    return "0,0," + initial_position_expression(mode, coil_length_prefix)


def projectile_move_reminder(mode: str = INITIAL_POSITION_ABSOLUTE, coil_length_prefix: str = "coil_Len") -> str:
    return "在绘制完动子后，沿Z+方向执行Move操作，Moving Vector为(" + projectile_move_vector(mode, coil_length_prefix) + ")"


def validate_normalized_initial_position(app: Any, coil_length_prefix: str = "coil_Len") -> None:
    """Reject invalid ratios before writing a circuit or an optimization setup."""
    initial_position_expression(INITIAL_POSITION_NORMALIZED, coil_length_prefix)
    ratio = PROJECTILE_INITIAL_Z_NORMALIZED_VARIABLE
    length = f"${coil_length_prefix}_1"
    values = verify_aedt_supported_real_variables(app, [ratio, length])
    if str(getattr(app.variable_manager.variables[ratio], "units", "") or "").strip():
        raise ValueError(f"{ratio} must be dimensionless (no units).")
    if not 0.0 <= values[ratio] <= 1.0:
        raise ValueError(f"{ratio} must be between 0 and 1 (inclusive).")
    if values[length] <= 0.0:
        raise ValueError(f"First coil length must be positive: {length}.")
