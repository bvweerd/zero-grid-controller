"""Pure control logic engine — no HA lifecycle dependencies."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .array import ArrayConfig
from .battery import BatteryConfig
from .const import (
    BATTERY_PENDING_S,
    CONTROL_DT_MAX,
    CONTROL_DT_MIN,
    STATUS_ACTIVE,
    STATUS_DEADBAND,
    STATUS_DISABLED,
    ControllerMode,
    ControllerStatus,
)
from .engine_arrays import ArrayLayer
from .engine_batteries import BatteryLayer
from .engine_loads import LoadLayer
from .load import LoadConfig
from .utils import (
    clamp,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class ControlCycleResult:
    """Data returned by one control cycle."""

    grid_raw_w: float
    grid_filtered_w: float
    pid_output_w: float
    status: ControllerStatus
    setpoints: dict[str, float] = field(default_factory=dict)
    battery_setpoints: dict[str, float] = field(default_factory=dict)
    load_setpoints: dict[str, float] = field(default_factory=dict)


class ControlEngine(ArrayLayer, LoadLayer, BatteryLayer):
    """Stateful control engine: owns PID, filter and all setpoint state.

    Holds no HA lifecycle state (no ConfigEntry, no DataUpdateCoordinator).
    All HA I/O is via the injected *hass* (for state reads) and *actuators*
    (for writes).  This keeps the coordinator thin — pure HA integration
    glue — and makes the control logic independently unit-testable.
    """

    async def enter_safe_state(
        self,
        arrays: list[ArrayConfig],
        batteries: list[BatteryConfig],
        loads: list[LoadConfig],
    ) -> None:
        """Move every actuator to the configured fail-safe position."""
        await self._actuators.enter_safe_state(
            arrays,
            batteries,
            self._current_setpoints,
            self._failsafe_mode,
            self._current_battery_setpoints,
        )
        await self._actuators.enter_load_safe_state(loads, self._current_load_setpoints)

    async def run_cycle(
        self,
        grid_raw: float | None,
        arrays: list[ArrayConfig],
        batteries: list[BatteryConfig],
        loads: list[LoadConfig],
        enabled: bool,
        calibrating: bool,
        grid_age_s: float = 0.0,
    ) -> ControlCycleResult:
        """Execute one full control cycle.

        *grid_raw* is None when the grid sensors are unavailable.
        *grid_age_s* is how long ago the meter reported it.
        """
        now = time.monotonic()
        sample_time = now - grid_age_s
        # Reports of the same reading differ by clock jitter only.
        if sample_time > self._sample_time + 0.5:
            if self._sample_time > 0:
                self._sample_interval_s = sample_time - self._sample_time
            self._sample_time = sample_time
        dt = clamp(now - self._last_update, CONTROL_DT_MIN, CONTROL_DT_MAX)
        self._last_update = now

        # 1. Grid unavailability → safe state
        if grid_raw is None:
            self._pid.reset()
            # Restart the EWM warm-up on recovery so stale filter state does
            # not bias the first cycles after an outage.
            self._filtered_w = None
            self._filter_sample_count = 0
            self._reseed_filter_after = None
            await self.enter_safe_state(arrays, batteries, loads)
            return ControlCycleResult(
                grid_raw_w=0.0,
                grid_filtered_w=0.0,
                pid_output_w=0.0,
                status=STATUS_DISABLED,
            )

        # 2. EWM filter
        reseed = (
            self._reseed_filter_after is not None
            and self._sample_time >= self._reseed_filter_after
        )
        if self._filtered_w is None or reseed:
            # First reading since the last correction settled: older samples
            # describe an error that has been corrected already.
            self._filtered_w = grid_raw
            self._reseed_filter_after = None
        else:
            self._filtered_w = (
                self._ewm_alpha * grid_raw + (1 - self._ewm_alpha) * self._filtered_w
            )
        filtered = self._filtered_w

        # Freeze integrator during EWM warm-up to avoid acting on biased
        # filter output.  Warmup length ≈ 3/α samples (95% settling time).
        self._filter_sample_count += 1
        warmup_samples = max(1, round(3.0 / max(self._ewm_alpha, 0.05)))
        if self._filter_sample_count <= warmup_samples:
            self._pid.freeze_integrator()

        # 3. Calibration guard — suspend normal control while calibrator owns actuators
        if calibrating:
            self._pid.freeze_integrator()
            return self._result(grid_raw, filtered, STATUS_DISABLED)

        # 4. Enable check
        if not enabled:
            self._pid.reset()
            await self.enter_safe_state(arrays, batteries, loads)
            return self._result(grid_raw, filtered, STATUS_DISABLED)

        # 4b. Maximize modes — static actuator positions, no PID
        if self._mode == ControllerMode.MAXIMIZE_EXPORT:
            self._pid.reset()
            await self._maximize(arrays, loads, batteries, export=True)
            return self._result(grid_raw, filtered, ControllerStatus.MAXIMIZING_EXPORT)
        if self._mode == ControllerMode.MAXIMIZE_IMPORT:
            self._pid.reset()
            await self._maximize(arrays, loads, batteries, export=False)
            return self._result(grid_raw, filtered, ControllerStatus.MAXIMIZING_IMPORT)

        await self._reassert_setpoints(arrays, batteries, now)
        self._refine_estimated_gain(arrays, now)

        # 5. Reactive battery state (pure reads) and PV recovery bias.
        # Recovery adds a virtual import so curtailed arrays gradually reopen
        # while reactive batteries still have spare charge capacity.
        # A scheduled battery whose optimizer sensor is unavailable falls back
        # to the reactive layer (SoC-aware, incremental) instead of silently
        # degrading to correction-only control.
        reactive_batteries, scheduled_batteries, schedule_values = (
            self._split_by_schedule(batteries)
        )
        battery_state = self._read_battery_states(reactive_batteries)
        recovery_w = self._pv_recovery_w(arrays, battery_state, filtered, now)

        # 5a. Deadband check (recovery deliberately bypasses the deadband —
        # the whole point is to act while the grid is already balanced)
        if (
            abs(filtered) < self._deadband_w
            and recovery_w == 0.0
            and not self._schedule_moved(scheduled_batteries, schedule_values)
        ):
            self._pid.freeze_integrator()
            return self._result(grid_raw, filtered, STATUS_DEADBAND)

        # 5b. Mode check — on the "allowed" side only a safe subset of the
        # actuators participates.  Opening our own PV on import is always
        # free energy and routing surplus into loads on export is always
        # useful; what the one-sided modes skip is fighting the allowed
        # direction (reducing loads in zero_export, curtailing PV in
        # zero_import).  Skipping the whole PID would leave PV curtailed
        # forever in zero_export after a single export event.
        allow_arrays = True
        allow_loads = True
        cycle_status: ControllerStatus = STATUS_ACTIVE
        if self._mode == ControllerMode.ZERO_IMPORT and filtered < -self._deadband_w:
            # Exporting is allowed: never curtail PV, but do route the
            # surplus into controllable loads (battery layer runs below).
            allow_arrays = False
            cycle_status = ControllerStatus.IDLE_EXPORT_OK
        elif self._mode == ControllerMode.ZERO_EXPORT and filtered > self._deadband_w:
            # Importing is allowed: never reduce loads for it, but do reopen
            # curtailed PV (battery layer runs below).
            allow_loads = False
            cycle_status = ControllerStatus.IDLE_IMPORT_OK
        arrays_active = arrays if allow_arrays else []
        loads_active = loads if allow_loads else []

        # 6. Scheduled batteries follow an external optimizer
        # (e.g. battery_controller) with a real-time grid correction on top.
        scheduled_pending_w = await self._command_scheduled_batteries(
            filtered, now, scheduled_batteries, schedule_values
        )

        # 6b. Reactive battery layer: incremental command, returns the grid
        # residual with the still-pending battery response fed forward so
        # downstream layers do not double-correct.  Runs in one-sided idle
        # modes too (charge on export in zero_import, discharge on import in
        # zero_export).
        residual = await self._command_batteries(
            filtered, now, reactive_batteries, battery_state, arrays, loads
        )
        residual -= scheduled_pending_w
        residual += recovery_w

        # 7. PID + actuator distribution (restricted to the allowed actuator
        # subset in one-sided modes)
        # 7a. PID on residual
        # Negate: positive output when importing (open PV / reduce load)
        pid_output = self._pid.compute(-residual, dt)
        pid_output = self._correct_windup(pid_output, residual, filtered)

        # 7b. Numeric correction
        remaining, load_absorbed_w, array_absorbed_w = await self._distribute(
            pid_output, now, arrays_active, loads_active
        )

        # Saturation anti-windup: freeze integrator when actuators cannot
        # absorb the requested correction (settling timers or at physical
        # limits).  Prevents further wind-up while the system is saturated.
        # Unwinding stays possible: an integral that opposes the error can
        # shrink the output below one setpoint unit, and freezing it there
        # would leave the grid error standing for good.
        if abs(pid_output) > 1.0 and abs(remaining) >= 0.95 * abs(pid_output):
            self._pid.freeze_integrator(allow_unwind=True)

        # 7c. Switch loads: feedforward of numeric load AND array changes
        # so switch decisions do not double-take corrections made this cycle
        residual = await self._apply_load_switch_hysteresis(
            residual + load_absorbed_w - array_absorbed_w, now, loads_active
        )

        # 7d. Switch arrays: hysteresis on updated residual
        residual = await self._apply_switch_hysteresis(residual, now, arrays_active)

        return self._result(grid_raw, filtered, cycle_status, pid_output)

    def _result(
        self,
        grid_raw: float,
        filtered: float,
        status: ControllerStatus,
        pid_output: float = 0.0,
    ) -> ControlCycleResult:
        """Return the outcome of this cycle with a copy of all setpoints."""
        return ControlCycleResult(
            grid_raw_w=grid_raw,
            grid_filtered_w=filtered,
            pid_output_w=pid_output,
            status=status,
            setpoints=dict(self._current_setpoints),
            battery_setpoints=dict(self._current_battery_setpoints),
            load_setpoints=dict(self._current_load_setpoints),
        )

    def _correct_windup(
        self, pid_output: float, residual: float, filtered: float
    ) -> float:
        """Drop an integral that drives the output against the residual.

        Returns the P-only output in that case. The threshold of 3x the
        deadband avoids triggering on normal oscillation around zero.
        """
        if abs(pid_output) > 3 * self._deadband_w:
            wrong_direction = (pid_output < 0 and residual > self._deadband_w) or (
                pid_output > 0 and residual < -self._deadband_w
            )
            if wrong_direction:
                p_only = self._pid.kp * residual
                _LOGGER.info(
                    "Integrator wind-up corrected: output %.0f W → %.0f W"
                    " (residual %.1f W, grid %.1f W)",
                    pid_output,
                    p_only,
                    residual,
                    filtered,
                )
                self._pid.set_integral(0.0)
                pid_output = p_only
        return pid_output

    async def _distribute(
        self,
        pid_output: float,
        now: float,
        arrays: list[ArrayConfig],
        loads: list[LoadConfig],
    ) -> tuple[float, float, float]:
        """Divide the PID output over the numeric loads and arrays.

        Returns (not absorbed, absorbed by loads, absorbed by arrays) in W.
        The absorbed power follows from what the layers return, so a load
        initialised from its entity mid-cycle causes no phantom feedforward.
        """
        if pid_output < 0:
            # Exporting surplus → increase loads, then curtail arrays
            after_loads = await self._distribute_to_numeric_loads(
                pid_output, now, loads
            )
            load_absorbed_w = after_loads - pid_output
            final_remaining = await self._distribute_to_numeric_arrays(
                after_loads, now, arrays
            )
            array_absorbed_w = after_loads - final_remaining
        else:
            # Importing deficit → open arrays, then reduce loads
            after_arrays = await self._distribute_to_numeric_arrays(
                pid_output, now, arrays
            )
            array_absorbed_w = pid_output - after_arrays
            final_remaining = await self._distribute_to_numeric_loads(
                after_arrays, now, loads
            )
            load_absorbed_w = final_remaining - after_arrays
        return final_remaining, load_absorbed_w, array_absorbed_w

    async def _maximize(
        self,
        arrays: list[ArrayConfig],
        loads: list[LoadConfig],
        batteries: list[BatteryConfig],
        *,
        export: bool,
    ) -> None:
        """Drive everything to maximum export, or to maximum import.

        Export: arrays to max, loads off, batteries discharge. Import is the
        reverse. SoC limits are respected: a battery at its limit is set to 0.
        Nothing is written when the entity already matches the target.
        """
        mode = "maximize_export" if export else "maximize_import"
        for array in arrays:
            new_sp = array.setpoint_max if export else array.setpoint_min
            try:
                await self._actuators.ensure_setpoint(array, new_sp)
            except Exception:
                _LOGGER.exception("Failed to set array %s for %s", array.name, mode)
                continue
            self._current_setpoints[array.name] = new_sp
        for load in loads:
            try:
                if load.is_switch:
                    await self._actuators.ensure_switch(
                        load.setpoint_entity, not export
                    )
                    level = 0.0 if export else 1.0
                else:
                    level = load.setpoint_min if export else load.setpoint_max
                    await self._actuators.ensure_numeric(load.setpoint_entity, level)
            except Exception:
                _LOGGER.exception("Failed to set load %s for %s", load.name, mode)
                continue
            self._current_load_setpoints[load.name] = level
        for battery in batteries:
            charge_cap, discharge_cap = self._battery_caps(battery)
            target = discharge_cap if export else -charge_cap
            try:
                await self._actuators.ensure_numeric(battery.setpoint_entity, target)
            except Exception:
                _LOGGER.exception("Failed to set battery %s for %s", battery.name, mode)
                continue
            self._current_battery_setpoints[battery.name] = target

    async def _reassert_setpoints(
        self, arrays: list[ArrayConfig], batteries: list[BatteryConfig], now: float
    ) -> None:
        """Repeat a setpoint that the device no longer has.

        An inverter that restarts goes back to its own limit. The controller
        works with increments on what it commanded last, so it would not
        notice: believing the limit is already at its minimum, it would never
        write again. When the device reports the same deviation after a second
        attempt it does not accept the value, and its own value is adopted.
        """
        for array in arrays:
            commanded = self._current_setpoints.get(array.name)
            if (
                commanded is None
                or not self._settled(self._settling_until.get(array.name, 0.0), now)
                or not self._actuators.reported_since_write(array.setpoint_entity)
            ):
                continue
            if self._actuators.array_matches(array, commanded):
                self._reasserted.pop(array.setpoint_entity, None)
                continue
            reported = self.entity_state(array.setpoint_entity)
            if self._reasserted.get(array.setpoint_entity) == reported:
                adopted = self._array_entity_setpoint(array)
                if adopted is not None:
                    self._current_setpoints[array.name] = adopted
                continue
            self._log_deviation(array.name, reported, commanded)
            try:
                await self._actuators.write_setpoint(array, commanded)
            except Exception:
                _LOGGER.exception("Failed to repeat setpoint for %s", array.name)
                continue
            self._reasserted[array.setpoint_entity] = reported
            self._start_settling(
                self._settling_until, array.name, now, array.settling_time_s
            )

        for battery in batteries:
            entity_id = battery.setpoint_entity
            commanded = self._current_battery_setpoints.get(battery.name)
            if (
                commanded is None
                or now < self._battery_pending_until.get(battery.name, 0.0)
                or not self._actuators.reported_since_write(entity_id)
            ):
                continue
            if self._actuators.numeric_matches(entity_id, commanded):
                self._reasserted.pop(entity_id, None)
                continue
            reported = self.entity_state(entity_id)
            if self._reasserted.get(entity_id) == reported:
                value = self.read_sensor_safe(entity_id)
                if value is not None:
                    self._current_battery_setpoints[battery.name] = value
                continue
            self._log_deviation(battery.name, reported, commanded)
            try:
                await self._actuators.write_numeric_entity(entity_id, commanded)
            except Exception:
                _LOGGER.exception("Failed to repeat setpoint for %s", battery.name)
                continue
            self._reasserted[entity_id] = reported
            self._battery_pending_until[battery.name] = now + BATTERY_PENDING_S

    @staticmethod
    def _log_deviation(name: str, reported: str | None, commanded: float) -> None:
        _LOGGER.warning(
            "%s reports setpoint %s instead of %s; sending it again",
            name,
            reported,
            commanded,
        )
