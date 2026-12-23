"""State and helpers shared by the layers of the control engine."""

from __future__ import annotations

import logging
import time

from homeassistant.core import HomeAssistant

from .actuator_manager import ActuatorManager
from .const import (
    CONTROL_INTERVAL_S,
    DEFAULT_FAILSAFE_MODE,
    GRID_SAMPLE_WAIT_MAX_S,
    ControllerMode,
)
from .load import LoadConfig
from .pid import PIDController
from .utils import (
    available_state,
    read_number,
    read_power_w,
)

_LOGGER = logging.getLogger(__name__)


class EngineState:
    """Setpoints, settling locks and sensor reads shared by all layers."""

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
        # Moment of the last battery command, and the power measured just before.
        self._battery_command: dict[str, tuple[float, float]] = {}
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
                    self._battery_command,
                    self._last_soc,
                ),
            ),
        ):
            for store in stores:
                for name in store.keys() - active:
                    del store[name]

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

    def _settled(self, until: float, now: float) -> bool:
        """Return True once a grid reading shows the effect of the last change.

        A meter that reports every 30-60 s still shows the old error when the
        settling time is over; correcting that again makes the loop oscillate.
        """
        if now < until:
            return False
        return self._sample_time >= until or now >= until + GRID_SAMPLE_WAIT_MAX_S

    @property
    def _slow_meter(self) -> bool:
        """True if the meter reports less often than the control cycle runs."""
        return self._sample_interval_s > 1.5 * CONTROL_INTERVAL_S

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
        if settle_s > 0 and self._slow_meter:
            self._reseed_filter_after = max(self._reseed_filter_after or 0.0, until)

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
