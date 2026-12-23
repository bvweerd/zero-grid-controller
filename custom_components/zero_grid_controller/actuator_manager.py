"""Actuator write helpers for the Zero Grid Controller."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import datetime

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .array import ArrayConfig
from .battery import BatteryConfig
from .const import (
    DEFAULT_FAILSAFE_MODE,
    FAILSAFE_MODE_CURTAIL,
    SERVICE_CALL_TIMEOUT_S,
)
from .load import LoadConfig
from .utils import available_state, last_reported, read_number

_LOGGER = logging.getLogger(__name__)


class ActuatorManager:
    """Handle actuator writes and fail-safe transitions."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._written_at: dict[str, datetime] = {}
        self._written_value: dict[str, float] = {}
        self._safe_state_failures: set[str] = set()

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    async def _call(
        self, domain: str, service: str, entity_id: str, **data: float
    ) -> None:
        """Call a service on an available entity, without waiting for ever.

        Raises HomeAssistantError when the entity is unavailable, so callers
        never record a setpoint the device did not receive, and TimeoutError
        when the service does not return.
        """
        if available_state(self._hass, entity_id) is None:
            raise HomeAssistantError(f"Entity {entity_id} is unavailable")
        async with asyncio.timeout(SERVICE_CALL_TIMEOUT_S):
            await self._hass.services.async_call(
                domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
            )
        self._written_at[entity_id] = dt_util.utcnow()

    async def write_numeric_entity(self, entity_id: str, value: float) -> None:
        """Write a value to a number or input_number entity."""
        domain = entity_id.split(".", 1)[0]
        if domain not in {"number", "input_number"}:
            raise ValueError(f"Unsupported numeric entity domain for {entity_id}")
        await self._call(domain, "set_value", entity_id, value=value)
        self._written_value[entity_id] = value

    async def write_switch_entity(self, entity_id: str, turn_on: bool) -> None:
        """Write on/off command to a switch or input_boolean entity."""
        domain = entity_id.split(".", 1)[0]
        await self._call(domain, "turn_on" if turn_on else "turn_off", entity_id)

    async def write_setpoint(self, array: ArrayConfig, value: float) -> None:
        """Write a setpoint to the configured inverter entity."""
        if array.is_switch:
            await self.write_switch_entity(array.setpoint_entity, value > 0)
        else:
            await self.write_numeric_entity(array.setpoint_entity, value)

    # ------------------------------------------------------------------
    # Writes that are skipped when the entity already matches
    # ------------------------------------------------------------------

    def numeric_matches(self, entity_id: str, target: float) -> bool:
        """Return True if the entity shows *target*.

        A device may round what it was sent to its own step size. Any other
        value within one step is a different setpoint: the controller writes
        whole units, also to an entity with a step of 100 W.
        """
        state = available_state(self._hass, entity_id)
        current = read_number(self._hass, entity_id)
        if state is None or current is None:
            return False
        try:
            step = float((getattr(state, "attributes", None) or {}).get("step", 0))
        except (TypeError, ValueError):
            step = 0.0
        rounded = self._written_value.get(entity_id) == target
        return abs(current - target) < (max(0.5, step) if rounded else 0.5)

    def switch_matches(self, entity_id: str, turn_on: bool) -> bool:
        """Return True if the entity already has the requested on/off state."""
        state = available_state(self._hass, entity_id)
        return state is not None and state.state == ("on" if turn_on else "off")

    def array_matches(self, array: ArrayConfig, target: float) -> bool:
        """Return True if the array's entity already shows *target*."""
        if array.is_switch:
            return self.switch_matches(array.setpoint_entity, target > 0)
        return self.numeric_matches(array.setpoint_entity, target)

    async def ensure_setpoint(self, array: ArrayConfig, target: float) -> None:
        """Write an array setpoint only when the entity does not match yet."""
        if not self.array_matches(array, target):
            await self.write_setpoint(array, target)

    async def ensure_numeric(self, entity_id: str, target: float) -> None:
        """Write a numeric entity only when it does not match yet."""
        if not self.numeric_matches(entity_id, target):
            await self.write_numeric_entity(entity_id, target)

    async def ensure_switch(self, entity_id: str, turn_on: bool) -> None:
        """Write a switch entity only when it does not match yet."""
        if not self.switch_matches(entity_id, turn_on):
            await self.write_switch_entity(entity_id, turn_on)

    def reported_since_write(self, entity_id: str) -> bool:
        """Return True if the entity reported a state after our last write to it."""
        written = self._written_at.get(entity_id)
        report = last_reported(self._hass, entity_id)
        return written is not None and report is not None and report > written

    # ------------------------------------------------------------------
    # Safe state
    # ------------------------------------------------------------------

    async def enter_safe_state(
        self,
        arrays: list[ArrayConfig],
        batteries: list[BatteryConfig],
        current_setpoints: dict[str, float],
        failsafe_mode: str = DEFAULT_FAILSAFE_MODE,
        current_battery_setpoints: dict[str, float] | None = None,
    ) -> None:
        """Move PV and batteries to a neutral fail-safe state.

        *failsafe_mode* selects the PV direction: "maximize" (default, for
        self-consumption setups) or "curtail" (for zero-export requirements).
        Called every cycle while the safe state lasts, so it enforces the
        position but only writes to entities that do not match.
        """
        curtail = failsafe_mode == FAILSAFE_MODE_CURTAIL
        for array in arrays:
            if array.is_switch and not curtail:
                continue  # a running switch array is safe where it is
            target = array.setpoint_min if curtail else array.setpoint_max
            if await self._try_safe_write(
                array.setpoint_entity,
                self.ensure_setpoint(array, target),
                f"Failed to set {array.name} to safe state {target}",
            ):
                current_setpoints[array.name] = target

        for battery in batteries:
            if (
                await self._try_safe_write(
                    battery.setpoint_entity,
                    self.ensure_numeric(battery.setpoint_entity, 0.0),
                    f"Failed to set battery {battery.name} to 0",
                )
                and current_battery_setpoints is not None
            ):
                current_battery_setpoints[battery.name] = 0.0

    async def enter_load_safe_state(
        self, loads: list[LoadConfig], current_setpoints: dict[str, float]
    ) -> None:
        """Move all loads to their minimum setpoint, or off."""
        for load in loads:
            target = 0.0 if load.is_switch else load.setpoint_min
            write = (
                self.ensure_switch(load.setpoint_entity, False)
                if load.is_switch
                else self.ensure_numeric(load.setpoint_entity, target)
            )
            if await self._try_safe_write(
                load.setpoint_entity,
                write,
                f"Failed to set load {load.name} to safe state",
            ):
                current_setpoints[load.name] = target

    async def _try_safe_write(
        self, entity_id: str, write: Awaitable[None], message: str
    ) -> bool:
        """Await *write*; log its failure once until it succeeds again."""
        try:
            await write
        except Exception as err:
            level = (
                logging.DEBUG
                if entity_id in self._safe_state_failures
                else logging.ERROR
            )
            self._safe_state_failures.add(entity_id)
            _LOGGER.log(level, "%s: %s", message, err or type(err).__name__)
            return False
        self._safe_state_failures.discard(entity_id)
        return True
