"""Repair issues for Zero Grid Controller."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ISSUE_GRID_SENSOR_UNAVAILABLE = "grid_sensor_unavailable"
ISSUE_EXPORT_SENSOR_MISSING = "export_sensor_missing"


def raise_grid_sensor_unavailable(hass: HomeAssistant) -> None:
    """Raise a repair issue when all configured grid sensors are unavailable."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_GRID_SENSOR_UNAVAILABLE,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_GRID_SENSOR_UNAVAILABLE,
    )


def dismiss_grid_sensor_unavailable(hass: HomeAssistant) -> None:
    """Dismiss the grid sensor unavailable repair issue."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_GRID_SENSOR_UNAVAILABLE)


def raise_export_sensor_missing(hass: HomeAssistant, entry_id: str) -> None:
    """Raise a repair issue when the grid meter does not seem to show export."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_EXPORT_SENSOR_MISSING}_{entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_EXPORT_SENSOR_MISSING,
    )


def dismiss_export_sensor_missing(hass: HomeAssistant, entry_id: str) -> None:
    """Dismiss the repair issue about the missing export sensor."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_EXPORT_SENSOR_MISSING}_{entry_id}")
