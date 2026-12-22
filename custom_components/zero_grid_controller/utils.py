"""Shared utility helpers for Zero Grid Controller."""

from __future__ import annotations

import math
from datetime import datetime

from homeassistant.core import HomeAssistant, State

# Multipliers converting a power sensor reading to Watts.
POWER_UNIT_FACTORS: dict[str, float] = {
    "W": 1.0,
    "kW": 1000.0,
    "MW": 1_000_000.0,
    "GW": 1_000_000_000.0,
    "mW": 0.001,
}


def available_state(hass: HomeAssistant, entity_id: str | None) -> State | None:
    """Return the entity state, or None if missing/unavailable/unknown."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    return state


def read_number(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Read a state as a finite float, or None.

    NaN and infinity count as unavailable: ``float()`` accepts both, and a
    single NaN would stay in the EWM filter and the integrator for good.
    """
    state = available_state(hass, entity_id)
    if state is None:
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def read_power_w(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Read a power sensor in Watts, converting its unit, or None."""
    value = read_number(hass, entity_id)
    state = available_state(hass, entity_id)
    if value is None or state is None:
        return None
    attributes = getattr(state, "attributes", None) or {}
    return value * power_unit_factor(attributes.get("unit_of_measurement"))


def last_reported(hass: HomeAssistant, entity_id: str | None) -> datetime | None:
    """When the entity last reported a value, changed or not."""
    state = available_state(hass, entity_id)
    return getattr(state, "last_reported", None)


def clamp(value: float, lo: float, hi: float) -> float:
    """Clamp value to [lo, hi]."""
    return max(lo, min(hi, value))


def power_unit_factor(unit: str | None) -> float:
    """Return the multiplier to convert a power reading to Watts.

    Unknown or missing units are assumed to already be Watts.
    """
    if unit is None:
        return 1.0
    return POWER_UNIT_FACTORS.get(unit, 1.0)
