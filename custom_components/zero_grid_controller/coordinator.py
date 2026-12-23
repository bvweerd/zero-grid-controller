"""Main coordinator for Zero Grid Controller."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from .sensor import ZGCCalibrationProgressSensor
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .actuator_manager import ActuatorManager
from .array import array_config_from_subentry
from .battery import battery_config_from_subentry
from .calibrator import ArrayCalibrator, CalibrationResult
from .const import (
    AGGRESSIVENESS_FACTORS,
    AGGRESSIVENESS_KI_RATIO,
    ARRAY_SUBENTRY_TYPE,
    BATTERY_SUBENTRY_TYPE,
    CALIBRATION_CONFIDENCE_MEASURED,
    CONF_AGGRESSIVENESS,
    CONF_CALIBRATION_CONFIDENCE,
    CONF_CONTROL_MODE,
    CONF_CONTROLLER_ENABLED,
    CONF_DEADBAND_W,
    CONF_DERIVED_MAX_POWER_W,
    CONF_EWM_ALPHA,
    CONF_FAILSAFE_MODE,
    CONF_GRID_EXPORT_SENSORS,
    CONF_GRID_IMPORT_SENSORS,
    CONF_GRID_TIMEOUT_S,
    CONF_KD,
    CONF_KI,
    CONF_KP,
    CONF_OUTPUT_MAX_W,
    CONF_SETTLING_DOWN_S,
    CONF_SETTLING_TIME_S,
    CONF_SETTLING_UP_S,
    CONF_W_PER_UNIT,
    CONTROL_INTERVAL_S,
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_CONTROL_MODE,
    DEFAULT_DEADBAND_W,
    DEFAULT_EWM_ALPHA,
    DEFAULT_FAILSAFE_MODE,
    DEFAULT_GRID_TIMEOUT_S,
    DEFAULT_KD,
    DEFAULT_KI,
    DEFAULT_OUTPUT_MAX_W,
    DOMAIN,
    EXPORT_CHECK_MIN_PV_W,
    EXPORT_CHECK_S,
    GRID_UNAVAILABLE_TOLERANCE_CYCLES,
    LOAD_SUBENTRY_TYPE,
    SERVICE_CALL_TIMEOUT_S,
    ControllerMode,
)
from .control_engine import ControlCycleResult, ControlEngine
from .load import load_config_from_subentry
from .pid import PIDController
from .repairs import (
    dismiss_export_sensor_missing,
    dismiss_grid_sensor_unavailable,
    raise_export_sensor_missing,
    raise_grid_sensor_unavailable,
)
from .utils import available_state, last_reported, read_number, read_power_w

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

# Backward-compatible alias: sensor.py and tests import ZGCResult from coordinator.
ZGCResult = ControlCycleResult


class ZeroGridCoordinator(DataUpdateCoordinator[ZGCResult]):
    """Central coordinator: reads grid, runs PID, distributes setpoints.

    This class is responsible for HA integration concerns only:
    - Config entry lifecycle (init, reload, persist calibration)
    - Grid sensor reading and HA repair notifications
    - Service and calibration orchestration

    All stateful control logic lives in ControlEngine.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        update_interval_s: int = CONTROL_INTERVAL_S,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"zero_grid_controller_{entry.entry_id}",
            update_interval=timedelta(seconds=update_interval_s),
        )
        self._entry = entry
        self._actuators = ActuatorManager(hass)
        self._calibrator: ArrayCalibrator | None = None
        self._calibration_task: asyncio.Task[object] | None = None
        self._grid_sensor_unavailable: bool = False
        self._grid_unavail_count: int = 0
        self._grid_was_negative: bool = False
        self._zero_grid_since: datetime | None = None
        # Set by sensor.py after entity registration
        self.calibration_progress_sensor: ZGCCalibrationProgressSensor | None = None

        self._init_from_entry(entry)

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_from_entry(self, entry: ConfigEntry) -> None:
        """Initialise / re-initialise all state from the config entry."""
        data = {**entry.data, **entry.options}

        # 1. Build subentry configs first — needed to derive output_max from
        #    calibrated PV capacity when the user has not set it explicitly.
        self.arrays = []
        self.batteries = []
        self.loads = []

        for subentry in entry.subentries.values():
            if subentry.subentry_type == ARRAY_SUBENTRY_TYPE:
                self.arrays.append(
                    array_config_from_subentry(subentry.subentry_id, subentry.data)
                )
            elif subentry.subentry_type == BATTERY_SUBENTRY_TYPE:
                self.batteries.append(
                    battery_config_from_subentry(subentry.subentry_id, subentry.data)
                )
            elif subentry.subentry_type == LOAD_SUBENTRY_TYPE:
                self.loads.append(
                    load_config_from_subentry(subentry.subentry_id, subentry.data)
                )

        # 2. PID gains: explicit config (written by calibration) takes priority;
        #    fall back to aggressiveness-derived values so the UI setting has an
        #    immediate effect even before calibration is run.
        self._aggressiveness: str = data.get(
            CONF_AGGRESSIVENESS, DEFAULT_AGGRESSIVENESS
        )
        if CONF_KP in data:
            kp = float(data[CONF_KP])
            ki = float(data.get(CONF_KI, DEFAULT_KI))
        else:
            factor = AGGRESSIVENESS_FACTORS.get(self._aggressiveness, 1.0)
            kp = round(factor, 4)
            ki = round(kp * AGGRESSIVENESS_KI_RATIO, 5)
        kd = float(data.get(CONF_KD, DEFAULT_KD))

        # 3. output_max: explicit config > sum of calibrated PV capacity > global default.
        #    Matching output_max to actual PV capacity keeps the anti-windup limit
        #    within the physically achievable range instead of the 10 kW default.
        if CONF_OUTPUT_MAX_W in data:
            output_max = float(data[CONF_OUTPUT_MAX_W])
        else:
            measured_pv_w = sum(
                a.derived_max_power_w
                for a in self.arrays
                if not a.is_switch and a.derived_max_power_w is not None
            )
            if measured_pv_w > 0:
                output_max = measured_pv_w
                _LOGGER.debug(
                    "output_max derived from calibrated PV capacity: %.0f W", output_max
                )
            else:
                output_max = DEFAULT_OUTPUT_MAX_W

        new_pid = PIDController(
            kp,
            ki,
            kd,
            setpoint=0.0,
            output_min=-output_max,
            output_max=output_max,
        )
        self._ewm_alpha = float(data.get(CONF_EWM_ALPHA, DEFAULT_EWM_ALPHA))
        self._deadband_w = float(data.get(CONF_DEADBAND_W, DEFAULT_DEADBAND_W))
        self._enabled: bool = bool(data.get(CONF_CONTROLLER_ENABLED, True))
        try:
            self._mode: ControllerMode = ControllerMode(
                data.get(CONF_CONTROL_MODE, DEFAULT_CONTROL_MODE)
            )
        except ValueError:
            _LOGGER.warning(
                "Invalid control_mode value %r — falling back to zero_grid",
                data.get(CONF_CONTROL_MODE),
            )
            self._mode = ControllerMode.ZERO_GRID

        self._failsafe_mode: str = data.get(CONF_FAILSAFE_MODE, DEFAULT_FAILSAFE_MODE)
        self._grid_timeout_s = float(
            data.get(CONF_GRID_TIMEOUT_S, DEFAULT_GRID_TIMEOUT_S)
        )
        self._import_sensors: list[str] = data.get(CONF_GRID_IMPORT_SENSORS, [])
        self._export_sensors: list[str] = data.get(CONF_GRID_EXPORT_SENSORS, [])
        if self._export_sensors:
            dismiss_export_sensor_missing(self.hass, entry.entry_id)

        if not hasattr(self, "_engine"):
            # First initialization — create the engine
            self._engine: ControlEngine = ControlEngine(
                hass=self.hass,
                pid=new_pid,
                actuators=self._actuators,
                ewm_alpha=self._ewm_alpha,
                deadband_w=self._deadband_w,
                mode=self._mode,
                failsafe_mode=self._failsafe_mode,
            )
        else:
            # Reload — update params, preserve all setpoint and filter state
            self._engine.update_params(
                new_pid,
                self._ewm_alpha,
                self._deadband_w,
                self._mode,
                failsafe_mode=self._failsafe_mode,
            )

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def reload_config(self) -> None:
        """Reload config entry data, preserving filter and PID integral state."""
        old_filtered = self._engine.filtered_w
        old_integral = self._engine.pid.integral

        self._init_from_entry(self._entry)

        # Restore continuity across the reload
        self._engine.restore_filter_state(old_filtered, old_integral)

        # Prune setpoint dicts so removed subentries don't leave stale state
        self._engine.prune_stale_keys(
            active_array_names={a.name for a in self.arrays},
            active_battery_names={b.name for b in self.batteries},
            active_load_names={ld.name for ld in self.loads},
        )

    async def start_calibration(self) -> list[CalibrationResult]:
        """Run calibration on all numeric arrays and persist results."""
        if self._calibrator is not None:
            _LOGGER.warning("Calibration already running")
            return []

        _sensor = self.calibration_progress_sensor
        if _sensor is not None:
            _sensor.set_status("running")

        self._calibrator = ArrayCalibrator(
            hass=self.hass,
            arrays=self.arrays,
            current_setpoints=self._engine.current_setpoints,
            aggressiveness=self._aggressiveness,
            write_setpoint=self._actuators.write_setpoint,
            sensor_reader=self,
            on_array_done=self._on_calibration_array_done,
            read_grid=self._read_grid,
        )
        self._calibration_task = asyncio.current_task()
        try:
            results = await self._calibrator.run()
        except Exception:
            if _sensor is not None:
                _sensor.set_status("failed")
            raise
        finally:
            self._calibrator = None
            self._calibration_task = None

        all_ok = bool(results) and all(r.success for r in results)
        if _sensor is not None:
            _sensor.set_status("done" if all_ok else "failed")

        await self._persist_calibration_results(results)
        return results

    def _on_calibration_array_done(self, completed: int, total: int) -> None:
        """Called by calibrator after each array completes."""
        _LOGGER.info("Calibration: %d / %d arrays done", completed, total)

    def abort_calibration(self) -> None:
        """Abort a running calibration."""
        if self._calibrator:
            self._calibrator.abort()

    async def async_stop_calibration(self) -> None:
        """Cancel a running calibration and wait until it restored its setpoint."""
        self.abort_calibration()
        task = self._calibration_task
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.wait({task}, timeout=2 * SERVICE_CALL_TIMEOUT_S)

    async def async_release_actuators(self) -> None:
        """Leave every actuator in its safe state; nothing will steer it any more."""
        await self._engine.enter_safe_state(self.arrays, self.batteries, self.loads)

    # ------------------------------------------------------------------
    # Update loop
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> ZGCResult:
        """Main control cycle, called every CONTROL_INTERVAL_S seconds."""
        try:
            grid_raw = await self._read_grid()
            if grid_raw is None:
                self._grid_unavail_count += 1
                if (
                    self._grid_unavail_count < GRID_UNAVAILABLE_TOLERANCE_CYCLES
                    and self.data is not None
                ):
                    # Transient dropout (e.g. an MQTT reconnect): hold all
                    # actuators and freeze the integrator instead of slamming
                    # PV limits around on a single bad poll.
                    _LOGGER.debug(
                        "Grid sensor(s) unavailable (%d/%d), holding state",
                        self._grid_unavail_count,
                        GRID_UNAVAILABLE_TOLERANCE_CYCLES,
                    )
                    self._engine.pid.freeze_integrator()
                    return self.data
                if not self._grid_sensor_unavailable:
                    self._grid_sensor_unavailable = True
                    raise_grid_sensor_unavailable(self.hass)
                    _LOGGER.warning(
                        "Grid sensor(s) unavailable or no longer reporting, "
                        "entering safe state"
                    )
                # Calibration would keep writing setpoints over the safe state.
                self.abort_calibration()
            else:
                self._grid_unavail_count = 0
                if self._grid_sensor_unavailable:
                    self._grid_sensor_unavailable = False
                    dismiss_grid_sensor_unavailable(self.hass)
            self._check_export_is_measured(grid_raw)

            return await self._engine.run_cycle(
                grid_raw=grid_raw,
                arrays=self.arrays,
                batteries=self.batteries,
                loads=self.loads,
                enabled=self._enabled,
                calibrating=self._calibrator is not None,
                grid_age_s=self.grid_report_age_s(),
            )
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="coordinator_update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    def _check_export_is_measured(self, grid_raw: float | None) -> None:
        """Warn when export most likely reads as 0 W, so nothing is curtailed.

        Without an export sensor the import sensor must go negative on export. A
        meter for import only shows exactly 0 W as long as the house exports; a
        net meter that is steered to zero keeps moving around it.
        """
        if self._export_sensors or self._grid_was_negative:
            return
        if grid_raw is not None and grid_raw < 0:
            self._grid_was_negative = True
            dismiss_export_sensor_missing(self.hass, self._entry.entry_id)
            return
        export_is_a_problem = self._mode in (
            ControllerMode.ZERO_GRID,
            ControllerMode.ZERO_EXPORT,
        )
        if grid_raw != 0 or not export_is_a_problem or not self._pv_is_producing():
            self._zero_grid_since = None
            return
        now = dt_util.utcnow()
        if self._zero_grid_since is None:
            self._zero_grid_since = now
        elif (now - self._zero_grid_since).total_seconds() >= EXPORT_CHECK_S:
            raise_export_sensor_missing(self.hass, self._entry.entry_id)

    def _pv_is_producing(self) -> bool:
        """Return True if the arrays deliver power, or could when not measured."""
        measured = [
            self.read_power_w(array.power_sensor_entity)
            for array in self.arrays
            if array.power_sensor_entity
        ]
        if measured:
            # Some inverters report production as a negative number
            produced = sum(abs(power) for power in measured if power is not None)
            return produced >= EXPORT_CHECK_MIN_PV_W
        return bool(self.arrays) and self.entity_state("sun.sun") == "above_horizon"

    # ------------------------------------------------------------------
    # HA enable/disable and PID control
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Return True if the controller is enabled."""
        return self._enabled

    def set_enabled(self, value: bool) -> None:
        """Enable or disable the controller."""
        self._enabled = value

    @property
    def mode(self) -> ControllerMode:
        """Return the current control mode."""
        return self._mode

    def set_mode(self, mode: ControllerMode) -> None:
        """Change the control mode immediately."""
        self._mode = mode
        self._engine.update_params(
            self._engine.pid,
            self._ewm_alpha,
            self._deadband_w,
            mode,
            failsafe_mode=self._failsafe_mode,
        )

    def reset_pid(self) -> None:
        """Reset the PID controller state."""
        self._engine.pid.reset()

    # ------------------------------------------------------------------
    # Sensor reading (satisfies SensorReader protocol)
    # ------------------------------------------------------------------

    def read_sensor_safe(self, entity_id: str) -> float | None:
        """Read a sensor state as float, returning None on unavailable/non-numeric."""
        return read_number(self.hass, entity_id)

    def read_power_w(self, entity_id: str) -> float | None:
        """Read a power sensor in Watts, converting kW/MW/mW units."""
        return read_power_w(self.hass, entity_id)

    def entity_state(self, entity_id: str) -> str | None:
        """Return entity state string, or None if missing/unavailable/unknown."""
        state = available_state(self.hass, entity_id)
        return None if state is None else str(state.state)

    def grid_report_age_s(self) -> float:
        """Seconds since any grid sensor last reported a value, changed or not.

        The newest report counts: with separate import and export sensors one
        of the two can sit at 0 W for hours while the meter is alive.
        """
        reports = [
            report
            for entity_id in (*self._import_sensors, *self._export_sensors)
            if (report := last_reported(self.hass, entity_id)) is not None
        ]
        if not reports:
            return 0.0
        return max(0.0, (dt_util.utcnow() - max(reports)).total_seconds())

    async def _read_grid(self) -> float | None:
        """Read and sum grid import/export sensors (in W).

        None when a sensor is unavailable or when the meter stopped reporting:
        steering on a frozen value winds the actuators to one of their limits.
        """
        if 0 < self._grid_timeout_s < self.grid_report_age_s():
            return None
        total = 0.0
        for sign, entity_ids in (
            (1.0, self._import_sensors),
            (-1.0, self._export_sensors),
        ):
            for entity_id in entity_ids:
                val = self.read_power_w(entity_id)
                if val is None:
                    return None
                total += sign * val
        return total

    # ------------------------------------------------------------------
    # Calibration persistence
    # ------------------------------------------------------------------

    async def _persist_calibration_results(
        self, results: list[CalibrationResult]
    ) -> None:
        """Persist w_per_unit and settling_time_s to each array's subentry."""
        updated_any = False
        for result in results:
            if not result.success:
                continue
            array = next((a for a in self.arrays if a.name == result.array_name), None)
            if array is None:
                continue
            for subentry in self._entry.subentries.values():
                if subentry.subentry_type != ARRAY_SUBENTRY_TYPE:
                    continue
                subentry_data = dict(subentry.data)
                from .const import CONF_ARRAY_NAME

                if subentry_data.get(CONF_ARRAY_NAME) != array.name:
                    continue
                new_data = {
                    **subentry_data,
                    CONF_W_PER_UNIT: result.w_per_unit,
                    CONF_SETTLING_TIME_S: result.settling_time_s,
                    CONF_SETTLING_DOWN_S: result.settling_down_s,
                    CONF_SETTLING_UP_S: result.settling_up_s,
                    CONF_CALIBRATION_CONFIDENCE: CALIBRATION_CONFIDENCE_MEASURED,
                    CONF_DERIVED_MAX_POWER_W: result.derived_max_power_w,
                }
                self.hass.config_entries.async_update_subentry(
                    self._entry, subentry, data=new_data
                )
                array.w_per_unit = result.w_per_unit
                array.settling_time_s = result.settling_time_s
                array.calibration_confidence = CALIBRATION_CONFIDENCE_MEASURED
                array.derived_max_power_w = result.derived_max_power_w
                array.settling_down_s = result.settling_down_s
                array.settling_up_s = result.settling_up_s
                updated_any = True
                _LOGGER.info(
                    "Calibration persisted for %s: %.2f W/unit, kp=%.4f",
                    array.name,
                    result.w_per_unit,
                    result.kp,
                )
                break

        if not updated_any:
            return

        pid_gains = self._compute_global_pid_gains()
        if pid_gains is None:
            return

        kp, ki = pid_gains
        options = {
            **self._entry.options,
            CONF_KP: kp,
            CONF_KI: ki,
        }
        self.hass.config_entries.async_update_entry(self._entry, options=options)
        self._engine.pid.set_gains(kp, ki, self._engine.pid.kd)

    def _compute_global_pid_gains(self) -> tuple[float, float] | None:
        """Compute global gains from measured numeric arrays."""
        total_w_per_unit = sum(
            array.w_per_unit
            for array in self.arrays
            if not array.is_switch
            and array.calibration_confidence == CALIBRATION_CONFIDENCE_MEASURED
        )
        if total_w_per_unit <= 0:
            return None

        factor = AGGRESSIVENESS_FACTORS.get(self._aggressiveness, 1.0)
        kp = round(factor, 4)
        ki = round(kp * AGGRESSIVENESS_KI_RATIO, 5)
        return kp, ki

    def _diagnostics_pid_basis(self) -> dict[str, object]:
        """Return the measured numeric arrays used for current PID tuning."""
        included_arrays = [
            array.name
            for array in self.arrays
            if not array.is_switch
            and array.calibration_confidence == CALIBRATION_CONFIDENCE_MEASURED
        ]
        total_w_per_unit = sum(
            array.w_per_unit for array in self.arrays if array.name in included_arrays
        )
        return {
            "total_w_per_unit": round(total_w_per_unit, 3),
            "included_arrays": included_arrays,
        }
