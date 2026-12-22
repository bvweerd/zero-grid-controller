"""Pure control logic engine — no HA lifecycle dependencies."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .actuator_manager import ActuatorManager
from .array import ArrayConfig
from .battery import BatteryConfig
from .const import (
    ARRAY_POWER_MAX_AGE_S,
    BATTERY_PENDING_S,
    BATTERY_WRITE_THRESHOLD_W,
    CALIBRATION_CONFIDENCE_MEASURED,
    CONTROL_DT_MAX,
    CONTROL_DT_MIN,
    CONTROL_INTERVAL_S,
    DEFAULT_FAILSAFE_MODE,
    GRID_SAMPLE_WAIT_MAX_S,
    PV_RECOVERY_STEP_W,
    PV_RECOVERY_TRACKING_TOLERANCE_W,
    STATUS_ACTIVE,
    STATUS_DEADBAND,
    STATUS_DISABLED,
    SWITCH_LOAD_OFF_FRACTION,
    ControllerMode,
    ControllerStatus,
)
from .load import LoadConfig
from .pid import PIDController
from .utils import (
    available_state,
    clamp,
    last_reported,
    read_number,
    read_power_w,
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


class ControlEngine:
    """Stateful control engine: owns PID, filter and all setpoint state.

    Holds no HA lifecycle state (no ConfigEntry, no DataUpdateCoordinator).
    All HA I/O is via the injected *hass* (for state reads) and *actuators*
    (for writes).  This keeps the coordinator thin — pure HA integration
    glue — and makes the control logic independently unit-testable.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        pid: PIDController,
        actuators: ActuatorManager,
        ewm_alpha: float,
        deadband_w: float,
        mode: ControllerMode = ControllerMode.ZERO_GRID,
        failsafe_mode: str = DEFAULT_FAILSAFE_MODE,
    ) -> None:
        self._hass = hass
        self._pid = pid
        self._actuators = actuators
        self._ewm_alpha = ewm_alpha
        self._deadband_w = deadband_w
        self._mode = mode
        self._failsafe_mode = failsafe_mode

        self._filtered_w: float | None = None
        self._filter_sample_count: int = 0
        self._last_update: float = time.monotonic()

        self._current_setpoints: dict[str, float] = {}
        self._current_battery_setpoints: dict[str, float] = {}
        self._current_load_setpoints: dict[str, float] = {}
        self._settling_until: dict[str, float] = {}
        self._load_settling_until: dict[str, float] = {}
        self._battery_pending_until: dict[str, float] = {}
        # When the grid reading of this cycle was taken (monotonic clock).
        self._sample_time: float = 0.0
        self._sample_interval_s: float = 0.0
        # Restart the filter at the first reading taken after this moment.
        self._reseed_filter_after: float | None = None
        # Entity value we already tried to correct once, by entity id.
        self._reasserted: dict[str, float | str | None] = {}
        self._last_soc: dict[str, float] = {}
        self._schedule_unavailable: set[str] = set()
        self._soc_unavailable: set[str] = set()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def pid(self) -> PIDController:
        """The PID controller instance."""
        return self._pid

    @property
    def filtered_w(self) -> float | None:
        """Current EWM-filtered grid power."""
        return self._filtered_w

    @property
    def current_setpoints(self) -> dict[str, float]:
        """Current array setpoints (by name)."""
        return self._current_setpoints

    @property
    def current_battery_setpoints(self) -> dict[str, float]:
        """Current battery setpoints (by name)."""
        return self._current_battery_setpoints

    @property
    def current_load_setpoints(self) -> dict[str, float]:
        """Current load setpoints (by name)."""
        return self._current_load_setpoints

    def update_params(
        self,
        pid: PIDController,
        ewm_alpha: float,
        deadband_w: float,
        mode: ControllerMode = ControllerMode.ZERO_GRID,
        failsafe_mode: str = DEFAULT_FAILSAFE_MODE,
    ) -> None:
        """Update PID and filter parameters, preserving all state dicts."""
        self._pid = pid
        self._ewm_alpha = ewm_alpha
        self._deadband_w = deadband_w
        self._mode = mode
        self._failsafe_mode = failsafe_mode

    def restore_filter_state(
        self,
        filtered_w: float | None,
        integral: float,
    ) -> None:
        """Restore EWM and integrator state after a config reload."""
        self._filtered_w = filtered_w
        self._pid.set_integral(integral)

    def prune_stale_keys(
        self,
        active_array_names: set[str],
        active_battery_names: set[str],
        active_load_names: set[str],
    ) -> None:
        """Remove setpoint/settling keys for subentries that no longer exist.

        In place: a running calibration holds a reference to the array dict.
        """
        for active, stores in (
            (active_array_names, (self._current_setpoints, self._settling_until)),
            (
                active_load_names,
                (self._current_load_setpoints, self._load_settling_until),
            ),
            (
                active_battery_names,
                (
                    self._current_battery_setpoints,
                    self._battery_pending_until,
                    self._last_soc,
                ),
            ),
        ):
            for store in stores:
                for name in store.keys() - active:
                    del store[name]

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
            return ControlCycleResult(
                grid_raw_w=grid_raw,
                grid_filtered_w=filtered,
                pid_output_w=0.0,
                status=STATUS_DISABLED,
                setpoints=dict(self._current_setpoints),
                battery_setpoints=dict(self._current_battery_setpoints),
                load_setpoints=dict(self._current_load_setpoints),
            )

        # 4. Enable check
        if not enabled:
            self._pid.reset()
            await self.enter_safe_state(arrays, batteries, loads)
            return ControlCycleResult(
                grid_raw_w=grid_raw,
                grid_filtered_w=filtered,
                pid_output_w=0.0,
                status=STATUS_DISABLED,
                setpoints=dict(self._current_setpoints),
                battery_setpoints=dict(self._current_battery_setpoints),
                load_setpoints=dict(self._current_load_setpoints),
            )

        # 4b. Maximize modes — static actuator positions, no PID
        if self._mode == ControllerMode.MAXIMIZE_EXPORT:
            self._pid.reset()
            await self._set_maximize_export(arrays, loads, batteries)
            return ControlCycleResult(
                grid_raw_w=grid_raw,
                grid_filtered_w=filtered,
                pid_output_w=0.0,
                status=ControllerStatus.MAXIMIZING_EXPORT,
                setpoints=dict(self._current_setpoints),
                load_setpoints=dict(self._current_load_setpoints),
                battery_setpoints=dict(self._current_battery_setpoints),
            )
        if self._mode == ControllerMode.MAXIMIZE_IMPORT:
            self._pid.reset()
            await self._set_maximize_import(arrays, loads, batteries)
            return ControlCycleResult(
                grid_raw_w=grid_raw,
                grid_filtered_w=filtered,
                pid_output_w=0.0,
                status=ControllerStatus.MAXIMIZING_IMPORT,
                setpoints=dict(self._current_setpoints),
                load_setpoints=dict(self._current_load_setpoints),
                battery_setpoints=dict(self._current_battery_setpoints),
            )

        await self._reassert_setpoints(arrays, batteries, now)
        self._refine_estimated_gain(arrays, now)

        # 5. Reactive battery state (pure reads) and PV recovery bias.
        # Recovery adds a virtual import so curtailed arrays gradually reopen
        # while reactive batteries still have spare charge capacity.
        # A scheduled battery whose optimizer sensor is unavailable falls back
        # to the reactive layer (SoC-aware, incremental) instead of silently
        # degrading to correction-only control.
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
            return ControlCycleResult(
                grid_raw_w=grid_raw,
                grid_filtered_w=filtered,
                pid_output_w=0.0,
                status=STATUS_DEADBAND,
                setpoints=dict(self._current_setpoints),
                battery_setpoints=dict(self._current_battery_setpoints),
                load_setpoints=dict(self._current_load_setpoints),
            )

        # 5b. Mode check — on the "allowed" side only a safe subset of the
        # actuators participates.  Opening our own PV on import is always
        # free energy and routing surplus into loads on export is always
        # useful; what the one-sided modes skip is fighting the allowed
        # direction (reducing loads in zero_export, curtailing PV in
        # zero_import).  Previously the whole PID was skipped, which left
        # PV curtailed forever in zero_export once a single export event
        # had occurred (nothing ever reopened it while importing).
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
        scheduled_pending_w = 0.0
        if scheduled_batteries:
            total_scheduled_cap = sum(b.max_charge_w for b in scheduled_batteries)
            for battery in scheduled_batteries:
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
                if (
                    previous is None
                    or abs(target - previous) >= BATTERY_WRITE_THRESHOLD_W
                ):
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

        # Back-calculation anti-windup (sign contradiction):
        # When the integral has wound up so far that it opposes the residual
        # the PID acts on, immediately reset it and use the P-only output for
        # this cycle.  Threshold of 3×deadband avoids triggering on normal
        # near-zero oscillation.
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

        # 7b. Numeric correction; absorption is derived from the
        # distribution return values so a load initialised from its
        # entity state mid-cycle does not produce a phantom feedforward.
        if pid_output < 0:
            # Exporting surplus → increase loads, then curtail arrays
            after_loads = await self._distribute_to_numeric_loads(
                pid_output, now, loads_active
            )
            load_absorbed_w = after_loads - pid_output
            final_remaining = await self._distribute_to_numeric_arrays(
                after_loads, now, arrays_active
            )
            array_absorbed_w = after_loads - final_remaining
        else:
            # Importing deficit → open arrays, then reduce loads
            after_arrays = await self._distribute_to_numeric_arrays(
                pid_output, now, arrays_active
            )
            array_absorbed_w = pid_output - after_arrays
            final_remaining = await self._distribute_to_numeric_loads(
                after_arrays, now, loads_active
            )
            load_absorbed_w = final_remaining - after_arrays

        # Saturation anti-windup: freeze integrator when actuators cannot
        # absorb the requested correction (settling timers or at physical
        # limits).  Prevents further wind-up while the system is saturated.
        # Unwinding stays possible: an integral that opposes the error can
        # shrink the output below one setpoint unit, and freezing it there
        # would leave the grid error standing for good.
        if abs(pid_output) > 1.0 and abs(final_remaining) >= 0.95 * abs(pid_output):
            self._pid.freeze_integrator(allow_unwind=True)

        # 7c. Switch loads: feedforward of numeric load AND array changes
        # so switch decisions do not double-take corrections made this cycle
        residual = await self._apply_load_switch_hysteresis(
            residual + load_absorbed_w - array_absorbed_w, now, loads_active
        )

        # 7d. Switch arrays: hysteresis on updated residual
        residual = await self._apply_switch_hysteresis(residual, now, arrays_active)

        return ControlCycleResult(
            grid_raw_w=grid_raw,
            grid_filtered_w=filtered,
            pid_output_w=pid_output,
            status=cycle_status,
            setpoints=dict(self._current_setpoints),
            battery_setpoints=dict(self._current_battery_setpoints),
            load_setpoints=dict(self._current_load_setpoints),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def read_sensor_safe(self, entity_id: str) -> float | None:
        """Read a sensor state as float, returning None on unavailable/non-numeric."""
        return read_number(self._hass, entity_id)

    def read_power_w(self, entity_id: str) -> float | None:
        """Read a power sensor in Watts, converting kW/MW/mW units."""
        return read_power_w(self._hass, entity_id)

    def entity_state(self, entity_id: str) -> str | None:
        """Return entity state string, or None if missing/unavailable/unknown."""
        state = available_state(self._hass, entity_id)
        return None if state is None else str(state.state)

    # ------------------------------------------------------------------
    # Settling and supervision of the actuators
    # ------------------------------------------------------------------

    def _settled(self, until: float, now: float) -> bool:
        """Return True once a grid reading shows the effect of the last change.

        A meter that reports every 30-60 s still shows the old error when the
        settling time is over; correcting that again makes the loop oscillate.
        """
        if now < until:
            return False
        return self._sample_time >= until or now >= until + GRID_SAMPLE_WAIT_MAX_S

    def _start_settling(
        self, store: dict[str, float], name: str, now: float, settle_s: float
    ) -> None:
        """Lock an actuator until its change has settled.

        A meter slower than the control cycle gives the filter too few samples
        to forget the error that was just corrected, so the filter then starts
        again afterwards. With a fast meter it keeps running and smooths noise.
        """
        until = now + settle_s
        store[name] = until
        slow_meter = self._sample_interval_s > 1.5 * CONTROL_INTERVAL_S
        if settle_s > 0 and slow_meter:
            self._reseed_filter_after = max(self._reseed_filter_after or 0.0, until)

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

    # ------------------------------------------------------------------
    # Reactive battery layer
    # ------------------------------------------------------------------

    def _read_battery_states(self, batteries: list[BatteryConfig]) -> BatteryState:
        """Read measured battery power and SoC-limited capacities.

        Measured power falls back to the commanded setpoint when the sensor
        is unavailable.  SoC at/above max_soc zeroes the charge capacity;
        SoC at/below min_soc zeroes the discharge capacity.
        """
        state = BatteryState()
        for battery in batteries:
            actual = self.read_power_w(battery.sensor_entity)
            if actual is None:
                actual = self._current_battery_setpoints.get(battery.name, 0.0)
            state.actuals[battery.name] = actual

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

    def _load_level(self, load: LoadConfig) -> float:
        """Current load level, reading the entity when not yet initialised.

        Prevents a load that is physically running (e.g. an EV charging
        right after a restart) from being treated as off before the engine
        has seen it, which would allow battery discharge into a reducible
        load.
        """
        known = self._current_load_setpoints.get(load.name)
        if known is not None:
            return known
        if load.is_switch:
            return 1.0 if self.entity_state(load.setpoint_entity) == "on" else 0.0
        value = self.read_sensor_safe(load.setpoint_entity)
        return value if value is not None else load.setpoint_min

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
        if any(now < until for until in self._battery_pending_until.values()):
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
            and now >= self._settling_until.get(a.name, 0.0)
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
            self._battery_pending_until[battery.name] = now + BATTERY_PENDING_S

        pending_w = sum(
            self._current_battery_setpoints.get(battery.name, 0.0)
            - battery_state.actuals[battery.name]
            for battery in batteries
            if now < self._battery_pending_until.get(battery.name, 0.0)
        )
        return filtered - pending_w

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

    async def _set_maximize_export(
        self,
        arrays: list[ArrayConfig],
        loads: list[LoadConfig],
        batteries: list[BatteryConfig],
    ) -> None:
        """Maximize export: arrays → max, loads → off, batteries → discharge max.

        SoC limits are respected: a battery at or below min_soc is set to 0
        instead of full discharge.  Writes are skipped when the entity already
        matches the target.
        """
        for array in arrays:
            new_sp = array.setpoint_max
            try:
                await self._actuators.ensure_setpoint(array, new_sp)
            except Exception:
                _LOGGER.exception(
                    "Failed to set array %s to max for maximize_export", array.name
                )
                continue
            self._current_setpoints[array.name] = new_sp
        for load in loads:
            try:
                if load.is_switch:
                    await self._actuators.ensure_switch(load.setpoint_entity, False)
                    self._current_load_setpoints[load.name] = 0.0
                else:
                    await self._actuators.ensure_numeric(
                        load.setpoint_entity, load.setpoint_min
                    )
                    self._current_load_setpoints[load.name] = load.setpoint_min
            except Exception:
                _LOGGER.exception(
                    "Failed to set load %s to min for maximize_export", load.name
                )
        for battery in batteries:
            target = self._battery_caps(battery)[1]
            try:
                await self._actuators.ensure_numeric(battery.setpoint_entity, target)
            except Exception:
                _LOGGER.exception(
                    "Failed to set battery %s to discharge for maximize_export",
                    battery.name,
                )
                continue
            self._current_battery_setpoints[battery.name] = target

    async def _set_maximize_import(
        self,
        arrays: list[ArrayConfig],
        loads: list[LoadConfig],
        batteries: list[BatteryConfig],
    ) -> None:
        """Maximize import: arrays → off, loads → max, batteries → charge max.

        SoC limits are respected: a battery at or above max_soc is set to 0
        instead of full charge.  Writes are skipped when the entity already
        matches the target.
        """
        for array in arrays:
            new_sp = array.setpoint_min
            try:
                await self._actuators.ensure_setpoint(array, new_sp)
            except Exception:
                _LOGGER.exception(
                    "Failed to set array %s to min for maximize_import", array.name
                )
                continue
            self._current_setpoints[array.name] = new_sp
        for load in loads:
            try:
                if load.is_switch:
                    await self._actuators.ensure_switch(load.setpoint_entity, True)
                    self._current_load_setpoints[load.name] = 1.0
                else:
                    await self._actuators.ensure_numeric(
                        load.setpoint_entity, load.setpoint_max
                    )
                    self._current_load_setpoints[load.name] = load.setpoint_max
            except Exception:
                _LOGGER.exception(
                    "Failed to set load %s to max for maximize_import", load.name
                )
        for battery in batteries:
            target = -self._battery_caps(battery)[0]
            try:
                await self._actuators.ensure_numeric(battery.setpoint_entity, target)
            except Exception:
                _LOGGER.exception(
                    "Failed to set battery %s to charge for maximize_import",
                    battery.name,
                )
                continue
            self._current_battery_setpoints[battery.name] = target
