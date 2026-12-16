"""Shared validation helpers for numeric configuration values."""
from __future__ import annotations
import math
from typing import Any

def is_finite_number(value: Any) -> bool:
    """Return True only for finite int/float values (excluding bool)."""
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False

def require_finite_positive(value: Any, name: str) -> float:
    """Return a finite positive float or raise a clear ValueError."""
    if not is_finite_number(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number greater than zero")
    return float(value)
