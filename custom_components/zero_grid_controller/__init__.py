"""Zero Grid Controller — Home Assistant custom integration.

Keeps net grid power close to 0 W by controlling PV inverter output limits
via a self-tuning PID controller.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    ARRAY_SUBENTRY_TYPE,
    BATTERY_SUBENTRY_TYPE,
    CONF_ARRAY_NAME,
    CONF_LOAD_NAME,
    CONF_LOAD_TYPE,
    CONF_NAME,
    CONF_OUTPUT_TYPE,
    DOMAIN,
    LOAD_SUBENTRY_TYPE,
    PLATFORMS,
    SERVICE_RECALIBRATE,
    SERVICE_RESET_PID,
)
from .coordinator import ZeroGridCoordinator
from .repairs import dismiss_export_sensor_missing

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_MANIFEST: dict[str, Any] = json.loads(
    (Path(__file__).parent / "manifest.json").read_text(encoding="utf-8")
)


@dataclass
class ZGCData:
    """Runtime data stored on the config entry."""

    coordinator: ZeroGridCoordinator
    device: DeviceInfo
    array_devices: dict[str, DeviceInfo] = field(default_factory=dict)
    battery_devices: dict[str, DeviceInfo] = field(default_factory=dict)
    load_devices: dict[str, DeviceInfo] = field(default_factory=dict)
    layout: dict[str, tuple[object, ...]] = field(default_factory=dict)


def _layout(entry: ConfigEntry) -> dict[str, tuple[object, ...]]:
    """Return the subentry properties that devices and entities are built from."""
    return {
        subentry_id: (
            subentry.subentry_type,
            *(
                subentry.data.get(key)
                for key in (
                    CONF_NAME,
                    CONF_ARRAY_NAME,
                    CONF_LOAD_NAME,
                    CONF_OUTPUT_TYPE,
                    CONF_LOAD_TYPE,
                )
            ),
        )
        for subentry_id, subentry in entry.subentries.items()
    }


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Zero Grid Controller from a config entry."""
    _LOGGER.info("Setting up Zero Grid Controller entry %s", entry.entry_id)
    # Unloading removed them; async_setup does not run again on a reload.
    _register_services(hass)

    name = entry.data.get(CONF_NAME, entry.title)
    version = _MANIFEST.get("version", "unknown")

    main_device: dict[str, Any] = {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": name,
        "manufacturer": "bvweerd",
        "model": "Zero Grid Controller",
        "sw_version": version,
    }

    coordinator = ZeroGridCoordinator(hass, entry)

    # Home Assistant 2026.9 links a child device to its hub by registry id
    # (``via_device_id``); the identifier tuple (``via_device``) is deprecated
    # and stops working in 2027.8. Older releases only know the tuple.
    hub_link: dict[str, Any] = {"via_device": (DOMAIN, entry.entry_id)}
    if "via_device_id" in DeviceInfo.__annotations__:
        hub_device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, **main_device
        )
        hub_link = {"via_device_id": hub_device.id}

    def _child_device(name: str, model: str, identifier: str) -> DeviceInfo:
        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, identifier)},
            "name": name,
            "manufacturer": "bvweerd",
            "model": model,
            **hub_link,
        }
        return DeviceInfo(**info)

    array_devices: dict[str, DeviceInfo] = {}
    battery_devices: dict[str, DeviceInfo] = {}
    load_devices: dict[str, DeviceInfo] = {}

    for subentry in entry.subentries.values():
        if subentry.subentry_type == ARRAY_SUBENTRY_TYPE:
            array_name = subentry.data.get("array_name", subentry.subentry_id)
            array_devices[subentry.subentry_id] = _child_device(
                array_name, "PV Array", subentry.subentry_id
            )
        elif subentry.subentry_type == BATTERY_SUBENTRY_TYPE:
            battery_name = subentry.data.get("name", subentry.title)
            battery_devices[subentry.subentry_id] = _child_device(
                battery_name, "Battery", subentry.subentry_id
            )
        elif subentry.subentry_type == LOAD_SUBENTRY_TYPE:
            load_name = subentry.data.get("load_name", subentry.title)
            load_devices[subentry.subentry_id] = _child_device(
                load_name, "Controllable Load", subentry.subentry_id
            )

    entry.runtime_data = ZGCData(
        coordinator=coordinator,
        device=DeviceInfo(**main_device),
        array_devices=array_devices,
        battery_devices=battery_devices,
        load_devices=load_devices,
        layout=_layout(entry),
    )

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _LOGGER.debug("Zero Grid Controller entry %s ready", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading Zero Grid Controller entry %s", entry.entry_id)
    coordinator: ZeroGridCoordinator | None = (
        entry.runtime_data.coordinator if entry.runtime_data is not None else None
    )
    if coordinator is not None:
        await coordinator.async_stop_calibration()
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry.runtime_data = None
        # Remove domain services when the last entry is unloaded.
        remaining = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and e.runtime_data is not None
        ]
        if not remaining:
            hass.services.async_remove(DOMAIN, SERVICE_RESET_PID)
            hass.services.async_remove(DOMAIN, SERVICE_RECALIBRATE)
        # A reload comes back within seconds and keeps the setpoints; an entry
        # that is being disabled leaves nobody to steer the actuators.
        if coordinator is not None and entry.disabled_by is not None:
            await coordinator.async_release_actuators()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Leave the actuators in their safe state when the entry is removed."""
    dismiss_export_sensor_missing(hass, entry.entry_id)
    if entry.disabled_by is None:
        await ZeroGridCoordinator(hass, entry).async_release_actuators()


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the integration domain."""
    _register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate config entries to the current schema version."""
    _LOGGER.debug(
        "Migrating Zero Grid Controller entry from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )
    # No migrations needed yet; this scaffold handles future version bumps.
    # When adding a migration, increment MINOR_VERSION (backward-compatible) or
    # VERSION (breaking) in ZeroGridConfigFlow and add a migration block here.
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow removal of stale subentry devices."""
    for identifier in device_entry.identifiers:
        if identifier[0] != DOMAIN:
            continue
        device_id = identifier[1]
        if device_id == config_entry.entry_id:
            return False
        if device_id in config_entry.subentries:
            return False
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when config/options change."""
    if entry.runtime_data is None:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    # Devices and entities follow the subentries, so adding, removing, renaming
    # or changing the type of one requires a full platform reload. For other
    # changes a lightweight coordinator reload is sufficient.
    if _layout(entry) != entry.runtime_data.layout:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    entry.runtime_data.coordinator.reload_config()


def _register_services(hass: HomeAssistant) -> None:
    """Register domain services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_RESET_PID):
        return

    async def _handle_reset_pid(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry_id and entry.entry_id != entry_id:
                continue
            if entry.runtime_data:
                entry.runtime_data.coordinator.reset_pid()

    hass.services.async_register(
        DOMAIN,
        SERVICE_RESET_PID,
        _handle_reset_pid,
        schema=vol.Schema({vol.Optional("entry_id"): str}),
    )

    async def _handle_recalibrate(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry_id and entry.entry_id != entry_id:
                continue
            if entry.runtime_data is None:
                continue
            hass.async_create_task(entry.runtime_data.coordinator.start_calibration())

    hass.services.async_register(
        DOMAIN,
        SERVICE_RECALIBRATE,
        _handle_recalibrate,
        schema=vol.Schema({vol.Optional("entry_id"): str}),
    )
