"""Control layer for the controllable loads."""

from __future__ import annotations

import logging

from .const import (
    SWITCH_LOAD_OFF_FRACTION,
)
from .engine_state import EngineState
from .load import LoadConfig
from .utils import (
    clamp,
)

_LOGGER = logging.getLogger(__name__)


class LoadLayer(EngineState):
    """Raises, lowers and switches controllable loads."""

    async def _distribute_to_numeric_loads(
        self, delta_w: float, now: float, loads: list[LoadConfig]
    ) -> float:
        """Distribute correction across numeric loads by priority (greedy).

        delta_w < 0: exporting surplus → increase loads, highest priority first.
        delta_w > 0: importing deficit → decrease loads, lowest priority first.

        Returns remaining unabsorbed delta_w.
        """
        active = [
            ld
            for ld in loads
            if not ld.is_switch
            and self._settled(self._load_settling_until.get(ld.name, 0.0), now)
        ]
        if not active or delta_w == 0:
            return delta_w

        # Initialise setpoints from actual entity state on first encounter
        for load in active:
            if load.name not in self._current_load_setpoints:
                value = self.read_sensor_safe(load.setpoint_entity)
                self._current_load_setpoints[load.name] = (
                    load.setpoint_min
                    if value is None
                    else clamp(value, load.setpoint_min, load.setpoint_max)
                )

        remaining = delta_w

        if delta_w < 0:
            # Exporting surplus → increase loads, highest priority (lowest number) first
            ordered = sorted(active, key=lambda ld: ld.priority)
            for load in ordered:
                if remaining >= 0:
                    break
                current = self._current_load_setpoints[load.name]
                available_w = load.headroom_increase_w(current)
                if available_w <= 0:
                    continue
                # Loads with a minimum active power only turn on when the
                # surplus covers that minimum — otherwise snapping up to the
                # minimum would create grid import.
                if (
                    load.absolute_min_w is not None
                    and current * load.w_per_unit < load.absolute_min_w
                    and -remaining < load.absolute_min_w
                ):
                    continue
                take_w = min(available_w, -remaining)
                delta_units = round(take_w / load.w_per_unit)
                if delta_units == 0:
                    continue
                new_sp = clamp(
                    current + delta_units, load.setpoint_min, load.setpoint_max
                )
                new_sp = load.snap_setpoint(new_sp, increasing=True)
                if new_sp == current:
                    continue
                actual_w = (new_sp - current) * load.w_per_unit
                try:
                    await self._actuators.write_numeric_entity(
                        load.setpoint_entity, new_sp
                    )
                except Exception:
                    _LOGGER.exception("Failed to write setpoint for load %s", load.name)
                    continue
                self._current_load_setpoints[load.name] = new_sp
                self._start_settling(
                    self._load_settling_until, load.name, now, load.settling_time_s
                )
                remaining += actual_w
        else:
            # Importing deficit → decrease loads, lowest priority (highest number) first
            ordered = sorted(active, key=lambda ld: -ld.priority)
            for load in ordered:
                if remaining <= 0:
                    break
                current = self._current_load_setpoints[load.name]
                available_w = load.headroom_decrease_w(current)
                if available_w <= 0:
                    continue
                take_w = min(available_w, remaining)
                delta_units = round(take_w / load.w_per_unit)
                if delta_units == 0:
                    continue
                new_sp = clamp(
                    current - delta_units, load.setpoint_min, load.setpoint_max
                )
                new_sp = load.snap_setpoint(new_sp, increasing=False)
                if new_sp == current:
                    continue
                actual_w = (current - new_sp) * load.w_per_unit
                try:
                    await self._actuators.write_numeric_entity(
                        load.setpoint_entity, new_sp
                    )
                except Exception:
                    _LOGGER.exception("Failed to write setpoint for load %s", load.name)
                    continue
                self._current_load_setpoints[load.name] = new_sp
                self._start_settling(
                    self._load_settling_until, load.name, now, load.settling_time_s
                )
                remaining -= actual_w

        return remaining

    async def _apply_load_switch_hysteresis(
        self, residual: float, now: float, loads: list[LoadConfig]
    ) -> float:
        """Turn switch loads on/off based on residual power.

        Returns updated residual with feedforward applied for each switch action.
        """
        for load in sorted(loads, key=lambda ld: ld.priority):
            if not load.is_switch:
                continue
            if now < self._load_settling_until.get(load.name, 0.0):
                continue

            # Initialise from actual entity state on first encounter
            if load.name not in self._current_load_setpoints:
                state_str = self.entity_state(load.setpoint_entity)
                if state_str is not None:
                    self._current_load_setpoints[load.name] = (
                        1.0 if state_str == "on" else 0.0
                    )
                else:
                    self._current_load_setpoints[load.name] = 0.0

            is_on = self._current_load_setpoints[load.name] > 0.0

            if not is_on and residual <= -load.power_w:
                try:
                    await self._actuators.write_switch_entity(
                        load.setpoint_entity, True
                    )
                except Exception:
                    _LOGGER.exception("Failed to turn on load %s", load.name)
                    continue
                self._current_load_setpoints[load.name] = 1.0
                self._load_settling_until[load.name] = now + load.switch_debounce_s
                residual += load.power_w
            elif is_on and residual >= SWITCH_LOAD_OFF_FRACTION * load.power_w:
                try:
                    await self._actuators.write_switch_entity(
                        load.setpoint_entity, False
                    )
                except Exception:
                    _LOGGER.exception("Failed to turn off load %s", load.name)
                    continue
                self._current_load_setpoints[load.name] = 0.0
                self._load_settling_until[load.name] = now + load.switch_debounce_s
                residual -= load.power_w

        return residual
