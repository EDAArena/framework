"""Validation of the physical objective vector returned by an adapter."""

import math


class InvalidObjectives(ValueError):
    """A required measurement is missing or invalid."""


_RATIO = ("fc", "coverage", "fraction", "soft_violation_ratio")
_COUNT = ("vectors", "patterns", "count", "logic_depth", "lut_count")
_SLACK = ("setup_wns", "setup_tns", "hold_wns", "hold_tns")
_SECONDS = ("solver_s", "time_s", "runtime_s", "judge_s", "convert_s")


def _check_value(name, v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise InvalidObjectives(f"{name}: not a number ({v!r})")
    if isinstance(v, float) and not math.isfinite(v):
        raise InvalidObjectives(f"{name}: {v} is not finite")
    if name in _RATIO:
        if not (0.0 <= v <= 1.0):
            raise InvalidObjectives(f"{name}: ratio {v} outside [0,1]")
    elif name in _COUNT:
        if isinstance(v, float) and not v.is_integer():
            raise InvalidObjectives(f"{name}: count {v} is not an integer")
        if v < 0:
            raise InvalidObjectives(f"{name}: count {v} is negative")
    elif name in _SECONDS:
        if v < 0:
            raise InvalidObjectives(f"{name}: time {v} is negative")
    elif name not in _SLACK:
        if v < 0:
            raise InvalidObjectives(f"{name}: {v} is negative")


def check_objectives(vec, required=None):
    """Validate one objective vector, returning it unchanged.

    `required` is the list of declared objective names. A vector missing one
    of them is rejected: the runner cannot tell a metric the submission did
    not produce from one the adapter forgot to measure, and both are failures.
    """
    if not isinstance(vec, dict):
        raise InvalidObjectives(f"objectives must be a dict, got {type(vec).__name__}")
    if not vec:
        raise InvalidObjectives("objectives is empty")
    if required:
        missing = [n for n in required if n not in vec]
        if missing:
            raise InvalidObjectives(
                f"missing declared objective(s): {', '.join(missing)}")
    for name, v in vec.items():
        _check_value(name, v)
    return vec
