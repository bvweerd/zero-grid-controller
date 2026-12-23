"""Control layer for the batteries."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .array import ArrayConfig
from .battery import BatteryConfig
from .const import (
    BATTERY_PENDING_S,
    BATTERY_WRITE_THRESHOLD_W,
    GRID_SAMPLE_WAIT_MAX_S,
    PV_RECOVERY_STEP_W,
    PV_RECOVERY_TRACKING_TOLERANCE_W,
    SAMPLE_JITTER_S,
    ControllerMode,
)
from .engine_state import EngineState
from .load import LoadConfig
from .utils import (
    clamp,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class BatteryState:
    """Measured state and effective capacities of reactive batteries this cycle."""

    actuals: dict[str, float] = field(default_factory=dict)
    charge_caps: dict[str, float] = field(default_factory=dict)
    discharge_caps: dict[str, float] = field(default_factory=dict)

    @property
    def total_actual(self) -> float:
        return sum(self.actuals.values())

    @property
    def total_charge_cap(self) -> float:
        return sum(self.charge_caps.values())

    @property
    def total_discharge_cap(self) -> float:
        return sum(self.discharge_caps.values())


class BatteryLayer(EngineState):
    """Commands the batteries within their power and SoC limits."""

    def _grid_predates_command(self, name: str, now: float) -> bool:
        """Return True while the grid reading is older than the last command."""
        if not self._slow_meter or name not in self._battery_command:
            return False
        commanded_at, _ = self._battery_command[name]
        return (
            self._sample_time <= commanded_at
            and now < commanded_at + GRID_SAMPLE_WAIT_MAX_S
        )

    def _battery_actual_w(self, battery: BatteryConfig, now: float) -> float:
        """Return the battery power that belongs to the current grid reading.

        A meter that reports every 30-60 s still shows the error that the last
        command corrected. Together with the new battery power it would be
        corrected twice, so the power from before the command counts until then.
        Falls back to the commanded setpoint when the sensor is unavailable.
        """
        if self._grid_predates_command(battery.name, now):
            return self._battery_command[battery.name][1]
        actual = self.read_power_w(battery.sensor_entity)
        if actual is None:
            return self._current_battery_setpoints.get(battery.name, 0.0)
        return actual

    def _battery_pending(self, name: str, now: float) -> bool:
        """Return True while the last command may not be visible in the readings."""
        return now < self._battery_pending_until.get(
            name, 0.0
        ) or self._grid_predates_command(name, now)

    def _start_battery_pending(
        self, battery: BatteryConfig, now: float, actual_w: float
    ) -> None:
        """Remember when and from which power the battery was commanded."""
        self._battery_pending_until[battery.name] = now + BATTERY_PENDING_S
        if not self._grid_predates_command(battery.name, now):
            self._battery_command[battery.name] = (now, actual_w)
        if self._slow_meter:
            # Later than now: this cycle's own reading may be 0 s old.
            self._reseed_filter_after = max(
                self._reseed_filter_after or 0.0, now + SAMPLE_JITTER_S
            )

    def _read_battery_states(
        self, batteries: list[BatteryConfig], now: float
    ) -> BatteryState:
        """Read measured battery power and SoC-limited capacities.

        SoC at/above max_soc zeroes the charge capacity;
        SoC at/below min_soc zeroes the discharge capacity.
        """
        state = BatteryState()
        for battery in batteries:
            state.actuals[battery.name] = self._battery_actual_w(battery, now)

            (
                state.charge_caps[battery.name],
                state.discharge_caps[battery.name],
            ) = self._battery_caps(battery)
        return state

    def _battery_caps(self, battery: BatteryConfig) -> tuple[float, float]:
        """Return (charge, discharge) capacity in W within the SoC limits."""
        soc = self._battery_soc(battery)
        return (
            0.0 if soc is not None and soc >= battery.max_soc else battery.max_charge_w,
            0.0
            if soc is not None and soc <= battery.min_soc
            else battery.max_discharge_w,
        )

    def _battery_soc(self, battery: BatteryConfig) -> float | None:
        """Return the battery SoC in %, or None when it is not known.

        While the sensor is unavailable the last known value counts, so a
        battery that was at its limit stays protected.
        """
        if not battery.soc_sensor_entity:
            return None
        soc = self.read_sensor_safe(battery.soc_sensor_entity)
        if soc is None:
            last = self._last_soc.get(battery.name)
            if battery.name not in self._soc_unavailable:
                self._soc_unavailable.add(battery.name)
                _LOGGER.warning(
                    "SoC sensor %s for battery %s is unavailable — %s",
                    battery.soc_sensor_entity,
                    battery.name,
                    "SoC limits are not enforced until it recovers"
                    if last is None
                    else f"using the last known value of {last:g} %",
                )
            return last
        self._last_soc[battery.name] = soc
        if battery.name in self._soc_unavailable:
            self._soc_unavailable.discard(battery.name)
            _LOGGER.info("SoC sensor for battery %s recovered", battery.name)
        return soc

    def _schedule_moved(
        self, batteries: list[BatteryConfig], schedule_values: dict[str, float]
    ) -> bool:
        """Return True if a schedule asks for something else than was commanded.

        A balanced grid must not keep a battery from following its schedule.
        """
        for battery in batteries:
            charge_cap, discharge_cap = self._battery_caps(battery)
            target = clamp(schedule_values[battery.name], -charge_cap, discharge_cap)
            commanded = self._current_battery_setpoints.get(battery.name)
            if commanded is None or abs(target - commanded) > max(
                self._deadband_w, BATTERY_WRITE_THRESHOLD_W
            ):
                return True
        return False

    def _discharge_allowed(
        self, arrays: list[ArrayConfig], loads: list[LoadConfig]
    ) -> bool:
        """Battery discharge is the last resort: PV at max and loads off/min."""
        numeric_arrays = [a for a in arrays if not a.is_switch]
        arrays_maxed = all(
            self._current_setpoints.get(a.name, a.setpoint_max) >= a.setpoint_max
            for a in numeric_arrays
        )
        loads_off = all(
            self._load_level(ld) <= (0.0 if ld.is_switch else ld.setpoint_min)
            for ld in loads
        )
        return arrays_maxed and loads_off

    def _pv_recovery_w(
        self,
        arrays: list[ArrayConfig],
        battery_state: BatteryState,
        filtered: float,
        now: float,
    ) -> float:
        """Virtual import to reopen curtailed PV while batteries can absorb it.

        Without this, arrays stay curtailed once the battery has backed off
        export: the grid sits at zero, so the PID never reopens them and the
        spare charge capacity is wasted.
        """
        if not battery_state.actuals:
            return 0.0
        # Recovery deliberately creates a transient export for the battery to
        # absorb — only valid in modes where export is acceptable.
        if self._mode not in (ControllerMode.ZERO_GRID, ControllerMode.ZERO_IMPORT):
            return 0.0
        # Only when the grid is balanced: real import opens arrays by itself,
        # and during export the battery layer is still absorbing.
        if abs(filtered) >= self._deadband_w:
            return 0.0
        # Hold off while a battery command is still pending settlement.
        if any(self._battery_pending(name, now) for name in battery_state.actuals):
            return 0.0
        # Only recover into batteries that actually track their commands —
        # otherwise a dead battery causes an endless open/curtail limit cycle.
        target_total = sum(
            self._current_battery_setpoints.get(name, 0.0)
            for name in battery_state.actuals
        )
        if (
            abs(target_total - battery_state.total_actual)
            > PV_RECOVERY_TRACKING_TOLERANCE_W
        ):
            return 0.0
        any_curtailed = any(
            not a.is_switch
            and a.name in self._current_setpoints
            and self._current_setpoints[a.name] < a.setpoint_max
            and self._settled(self._settling_until.get(a.name, 0.0), now)
            for a in arrays
        )
        if not any_curtailed:
            return 0.0
        charging_w = max(0.0, -battery_state.total_actual)
        spare_charge_w = battery_state.total_charge_cap - charging_w
        if spare_charge_w <= 0.0:
            return 0.0
        return min(spare_charge_w, PV_RECOVERY_STEP_W)

    async def _command_batteries(
        self,
        filtered: float,
        now: float,
        batteries: list[BatteryConfig],
        battery_state: BatteryState,
        arrays: list[ArrayConfig],
        loads: list[LoadConfig],
    ) -> float:
        """Incrementally command reactive batteries to absorb the grid error.

        The desired total battery power is the *measured* total plus the grid
        error (negative = charge), clamped to SoC-limited capacities.
        Discharge is only allowed as a last resort (PV maxed, loads off).

        Returns the residual grid power for downstream layers: the measured
        grid minus the commanded-but-not-yet-measured battery response.  The
        feedforward expires after BATTERY_PENDING_S so a non-responsive
        battery cannot suppress curtailment indefinitely.
        """
        if not batteries:
            return filtered

        total_charge_cap = battery_state.total_charge_cap
        total_discharge_cap = (
            battery_state.total_discharge_cap
            if self._discharge_allowed(arrays, loads)
            else 0.0
        )
        desired_total = clamp(
            battery_state.total_actual + filtered,
            -total_charge_cap,
            total_discharge_cap,
        )

        # Distribute proportionally to per-battery capacity in the active
        # direction (SoC-limited batteries automatically get a zero share).
        for battery in batteries:
            if desired_total < 0 and total_charge_cap > 0:
                target = (
                    desired_total
                    * battery_state.charge_caps[battery.name]
                    / total_charge_cap
                )
            elif desired_total > 0 and total_discharge_cap > 0:
                target = (
                    desired_total
                    * battery_state.discharge_caps[battery.name]
                    / total_discharge_cap
                )
            else:
                target = 0.0

            # Initialise from the actual entity state on first encounter so an
            # already-zero battery is not written to needlessly.
            previous = self._current_battery_setpoints.get(battery.name)
            if previous is None:
                previous = self.read_sensor_safe(battery.setpoint_entity) or 0.0
                self._current_battery_setpoints[battery.name] = previous
            if abs(target - previous) < BATTERY_WRITE_THRESHOLD_W:
                continue
            try:
                await self._actuators.write_numeric_entity(
                    battery.setpoint_entity, target
                )
            except Exception:
                _LOGGER.exception(
                    "Failed to write battery setpoint for %s", battery.name
                )
                continue
            self._current_battery_setpoints[battery.name] = target
            self._start_battery_pending(
                battery, now, battery_state.actuals[battery.name]
            )

        pending_w = sum(
            self._current_battery_setpoints.get(battery.name, 0.0)
            - battery_state.actuals[battery.name]
            for battery in batteries
            if self._battery_pending(battery.name, now)
        )
        return filtered - pending_w

    def _split_by_schedule(
        self, batteries: list[BatteryConfig]
    ) -> tuple[list[BatteryConfig], list[BatteryConfig], dict[str, float]]:
        """Return (reactive, scheduled, schedule in W by name)."""
        scheduled_batteries: list[BatteryConfig] = []
        reactive_batteries: list[BatteryConfig] = []
        schedule_values: dict[str, float] = {}
        for battery in batteries:
            if not battery.schedule_sensor_entity:
                reactive_batteries.append(battery)
                continue
            schedule_w = self.read_power_w(battery.schedule_sensor_entity)
            if schedule_w is None:
                if battery.name not in self._schedule_unavailable:
                    self._schedule_unavailable.add(battery.name)
                    _LOGGER.warning(
                        "Schedule sensor %s for battery %s is unavailable — "
                        "falling back to reactive control",
                        battery.schedule_sensor_entity,
                        battery.name,
                    )
                reactive_batteries.append(battery)
                continue
            if battery.name in self._schedule_unavailable:
                self._schedule_unavailable.discard(battery.name)
                _LOGGER.info("Schedule sensor for battery %s recovered", battery.name)
            schedule_values[battery.name] = schedule_w
            scheduled_batteries.append(battery)
        return reactive_batteries, scheduled_batteries, schedule_values

    async def _command_scheduled_batteries(
        self,
        filtered: float,
        now: float,
        batteries: list[BatteryConfig],
        schedule_values: dict[str, float],
    ) -> float:
        """Follow the schedule, corrected for the current grid error.

        Returns the commanded power that is not measured yet, in W.
        """
        scheduled_pending_w = 0.0
        total_scheduled_cap = sum(b.max_charge_w for b in batteries)
        for battery in batteries:
            schedule_w = schedule_values[battery.name]
            # Proportional reactive correction: adjusts schedule up/down based on
            # the current grid error.  filtered > 0 → importing → push toward
            # discharge (positive correction); filtered < 0 → exporting → push
            # toward charge (negative correction).
            correction = (
                filtered * (battery.max_charge_w / total_scheduled_cap)
                if total_scheduled_cap > 0
                else 0.0
            )
            # SoC limits also bound the corrected target: no charging at
            # or above max_soc, no discharging at or below min_soc.
            charge_cap, discharge_cap = self._battery_caps(battery)
            target = clamp(schedule_w + correction, -charge_cap, discharge_cap)

            actual = self.read_power_w(battery.sensor_entity)
            if actual is None:
                actual = self._current_battery_setpoints.get(battery.name, 0.0)

            previous = self._current_battery_setpoints.get(battery.name)
            if previous is None or abs(target - previous) >= BATTERY_WRITE_THRESHOLD_W:
                try:
                    await self._actuators.write_numeric_entity(
                        battery.setpoint_entity, target
                    )
                except Exception:
                    _LOGGER.exception(
                        "Failed to write schedule setpoint for %s", battery.name
                    )
                    continue
                self._current_battery_setpoints[battery.name] = target
                self._battery_pending_until[battery.name] = now + BATTERY_PENDING_S

            # Feed the commanded-but-not-yet-measured battery response
            # forward so the PID does not correct the same grid error a
            # second time (which oscillates: combined loop gain ≈ 2).
            if now < self._battery_pending_until.get(battery.name, 0.0):
                scheduled_pending_w += (
                    self._current_battery_setpoints.get(battery.name, 0.0) - actual
                )
        return scheduled_pending_w
