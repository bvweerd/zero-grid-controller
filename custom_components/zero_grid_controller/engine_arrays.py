"""Control layer for the PV arrays."""

from __future__ import annotations

import logging

from homeassistant.util import dt as dt_util

from .array import ArrayConfig
from .const import (
    ARRAY_POWER_MAX_AGE_S,
    CALIBRATION_CONFIDENCE_MEASURED,
)
from .engine_state import EngineState
from .utils import (
    clamp,
    last_reported,
)

_LOGGER = logging.getLogger(__name__)


class ArrayLayer(EngineState):
    """Curtails and reopens PV arrays."""

    def _array_entity_setpoint(self, array: ArrayConfig) -> float | None:
        """Return the array's setpoint as its entity shows it, or None."""
        if array.is_switch:
            state = self.entity_state(array.setpoint_entity)
            if state is None:
                return None
            return array.setpoint_max if state == "on" else array.setpoint_min
        value = self.read_sensor_safe(array.setpoint_entity)
        if value is None:
            return None
        return clamp(value, array.setpoint_min, array.setpoint_max)

    def _array_power_w(self, array: ArrayConfig) -> float | None:
        """Return the array's measured output, or None without a recent reading."""
        if array.power_sensor_entity is None:
            return None
        report = last_reported(self._hass, array.power_sensor_entity)
        if (
            report is None
            or (dt_util.utcnow() - report).total_seconds() > ARRAY_POWER_MAX_AGE_S
        ):
            return None
        return self.read_power_w(array.power_sensor_entity)

    def _refine_estimated_gain(self, arrays: list[ArrayConfig], now: float) -> None:
        """Raise an estimated W/unit that the measured output proves too low.

        An array cannot deliver more than its limit allows, so output divided
        by setpoint is a lower bound for W/unit. Without this a 5 kW inverter
        left at the default of 10 W/unit gets a loop gain of 5 and oscillates.
        Only valid while the setpoint has not moved for a while: right after a
        reduction the output still belongs to the previous setpoint.
        """
        for array in arrays:
            if (
                array.is_switch
                or array.calibration_confidence == CALIBRATION_CONFIDENCE_MEASURED
                or now
                < self._settling_until.get(array.name, 0.0) + ARRAY_POWER_MAX_AGE_S
            ):
                continue
            setpoint = self._current_setpoints.get(array.name)
            if setpoint is None:
                setpoint = self._array_entity_setpoint(array)
            power_w = self._array_power_w(array)
            if power_w is None or setpoint is None:
                continue
            if setpoint < 0.1 * array.setpoint_max:
                continue
            bound = power_w / setpoint
            if bound > 1.1 * array.w_per_unit:
                _LOGGER.info(
                    "%s delivers %.0f W at setpoint %g: using %.1f W/unit instead"
                    " of the estimated %.1f. Run calibration for an exact value",
                    array.name,
                    power_w,
                    setpoint,
                    bound,
                    array.w_per_unit,
                )
                array.w_per_unit = bound

    def _curtail_base(self, array: ArrayConfig) -> float:
        """Setpoint from which curtailing has an effect.

        With little sun the output is far below the limit, and lowering the
        limit in steps does nothing until it reaches the output. Start there
        when a calibrated array with a power sensor tells where that is.
        """
        current = self._current_setpoints[array.name]
        if (
            array.calibration_confidence != CALIBRATION_CONFIDENCE_MEASURED
            or array.w_per_unit <= 0
        ):
            return current
        power_w = self._array_power_w(array)
        if power_w is None:
            return current
        return clamp(power_w / array.w_per_unit, array.setpoint_min, current)

    async def _distribute_to_numeric_arrays(
        self, delta_w: float, now: float, arrays: list[ArrayConfig]
    ) -> float:
        """Distribute PID output across numeric arrays by available headroom.

        Returns the remaining unabsorbed delta_w (for passing on to loads).
        """
        active = [
            a
            for a in arrays
            if not a.is_switch
            and self._settled(self._settling_until.get(a.name, 0.0), now)
        ]
        if not active or delta_w == 0:
            return delta_w

        # Initialise setpoints from actual entity state on first encounter so
        # headroom is computed from the real position, not assumed setpoint_max.
        for a in active:
            if a.name not in self._current_setpoints:
                known = self._array_entity_setpoint(a)
                self._current_setpoints[a.name] = (
                    a.setpoint_max if known is None else known
                )

        # delta_w > 0: import → open PV (raise setpoint) → headroom_down
        # delta_w < 0: export → curtail PV (lower setpoint) → headroom_up
        bases = {
            a.name: self._current_setpoints[a.name]
            if delta_w > 0
            else self._curtail_base(a)
            for a in active
        }
        headrooms = {
            a.name: (
                a.headroom_down_w(bases[a.name])
                if delta_w > 0
                else a.headroom_up_w(bases[a.name])
            )
            for a in active
        }
        total_headroom = sum(headrooms.values())
        if total_headroom <= 0:
            return delta_w

        total_absorbed_w = 0.0
        for array in active:
            if array.w_per_unit == 0:
                continue
            share_w = delta_w * headrooms[array.name] / total_headroom
            delta_units = round(share_w / array.w_per_unit)
            if delta_units == 0:
                continue

            # Cloud-shadow guard: only block when *opening* the limit.
            if delta_units > 0 and not self._can_open(array):
                continue

            base = bases[array.name]
            new_sp = clamp(
                round(base) + delta_units, array.setpoint_min, array.setpoint_max
            )
            if new_sp == self._current_setpoints[array.name]:
                continue

            try:
                await self._actuators.write_setpoint(array, new_sp)
            except Exception:
                _LOGGER.exception("Failed to write setpoint for array %s", array.name)
                continue
            total_absorbed_w += (new_sp - base) * array.w_per_unit
            self._current_setpoints[array.name] = new_sp
            settle_s = (
                (array.settling_up_s or array.settling_time_s)
                if delta_units > 0
                else (array.settling_down_s or array.settling_time_s)
            )
            self._start_settling(self._settling_until, array.name, now, settle_s)

        return delta_w - total_absorbed_w

    def _can_open(self, array: ArrayConfig) -> bool:
        """Return True if the array may increase its setpoint (cloud-shadow guard).

        Prevents raising the limit when the inverter's actual output is well
        below the current commanded value — a sign of cloud shadow.  Fails
        open when no sensor is configured or the sensor is unavailable.
        """
        if array.power_sensor_entity is None:
            return True
        actual = self.read_power_w(array.power_sensor_entity)
        if actual is None:
            return True
        current_sp = self._current_setpoints.get(array.name, array.setpoint_max)
        return actual >= (current_sp - 1) * array.w_per_unit

    async def _apply_switch_hysteresis(
        self, residual: float, now: float, arrays: list[ArrayConfig]
    ) -> float:
        """Turn switch arrays on/off based on residual power.

        Returns the residual with feedforward applied for each switch action.
        """
        for array in arrays:
            if not array.is_switch:
                continue
            if now < self._settling_until.get(array.name, 0.0):
                continue

            if array.name not in self._current_setpoints:
                known = self._array_entity_setpoint(array)
                self._current_setpoints[array.name] = (
                    array.setpoint_min if known is None else known
                )
            current = self._current_setpoints[array.name]
            is_on = current > array.setpoint_min

            if not is_on and residual >= array.switch_on_threshold_w:
                new_sp = array.setpoint_max
                residual_delta = -array.max_power_w
            elif is_on and residual <= -array.switch_off_threshold_w:
                new_sp = array.setpoint_min
                residual_delta = array.max_power_w
            else:
                continue

            try:
                await self._actuators.write_setpoint(array, new_sp)
            except Exception:
                _LOGGER.exception("Failed to toggle switch array %s", array.name)
                continue
            self._current_setpoints[array.name] = new_sp
            self._settling_until[array.name] = now + array.switch_debounce_s
            residual += residual_delta

        return residual
