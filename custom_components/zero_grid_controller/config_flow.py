"""Config flow for Zero Grid Controller."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult, SubentryFlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import selector

from .const import (
    ARRAY_SUBENTRY_TYPE,
    BATTERY_SUBENTRY_TYPE,
    CALIBRATION_CONFIDENCE_ESTIMATED,
    CONF_AGGRESSIVENESS,
    CONF_ARRAY_NAME,
    CONF_BATTERY_MAX_CHARGE_W,
    CONF_BATTERY_MAX_DISCHARGE_W,
    CONF_BATTERY_MAX_SOC,
    CONF_BATTERY_MIN_SOC,
    CONF_BATTERY_SCHEDULE_SENSOR,
    CONF_BATTERY_SENSOR,
    CONF_BATTERY_SETPOINT_ENTITY,
    CONF_BATTERY_SOC_SENSOR,
    CONF_CALIBRATION_CONFIDENCE,
    CONF_CONTROL_MODE,
    CONF_DEADBAND_W,
    CONF_DERIVED_MAX_POWER_W,
    CONF_EWM_ALPHA,
    CONF_FAILSAFE_MODE,
    CONF_GRID_EXPORT_SENSORS,
    CONF_GRID_IMPORT_SENSORS,
    CONF_GRID_TIMEOUT_S,
    CONF_KI,
    CONF_KP,
    CONF_LOAD_ABSOLUTE_MIN_W,
    CONF_LOAD_NAME,
    CONF_LOAD_POWER_W,
    CONF_LOAD_PRIORITY,
    CONF_LOAD_TYPE,
    CONF_NAME,
    CONF_OUTPUT_TYPE,
    CONF_POWER_SENSOR_ENTITY,
    CONF_SETPOINT_ENTITY,
    CONF_SETPOINT_MAX,
    CONF_SETPOINT_MIN,
    CONF_SETTLING_DOWN_S,
    CONF_SETTLING_TIME_S,
    CONF_SETTLING_UP_S,
    CONF_SWITCH_DEBOUNCE_S,
    CONF_SWITCH_OFF_THRESHOLD_W,
    CONF_SWITCH_ON_THRESHOLD_W,
    CONF_W_PER_UNIT,
    DEFAULT_AGGRESSIVENESS,
    DEFAULT_BATTERY_MAX_CHARGE_W,
    DEFAULT_BATTERY_MAX_DISCHARGE_W,
    DEFAULT_BATTERY_MAX_SOC,
    DEFAULT_BATTERY_MIN_SOC,
    DEFAULT_CONTROL_MODE,
    DEFAULT_DEADBAND_W,
    DEFAULT_EWM_ALPHA,
    DEFAULT_FAILSAFE_MODE,
    DEFAULT_GRID_TIMEOUT_S,
    DEFAULT_LOAD_DEBOUNCE_S,
    DEFAULT_LOAD_PRIORITY,
    DEFAULT_SETPOINT_MAX,
    DEFAULT_SETPOINT_MIN,
    DEFAULT_SETTLING_TIME_S,
    DEFAULT_SWITCH_DEBOUNCE_S,
    DEFAULT_SWITCH_OFF_THRESHOLD_W,
    DEFAULT_SWITCH_ON_THRESHOLD_W,
    DEFAULT_W_PER_UNIT,
    DOMAIN,
    FAILSAFE_MODE_CURTAIL,
    FAILSAFE_MODE_MAXIMIZE,
    LOAD_SUBENTRY_TYPE,
    LOAD_TYPE_NUMERIC,
    LOAD_TYPE_SWITCH,
    OUTPUT_TYPE_PERCENT,
    OUTPUT_TYPE_SWITCH,
    OUTPUT_TYPE_WATT,
    ControllerMode,
)

_LOGGER = logging.getLogger(__name__)

_POWER_SENSOR_MULTI = selector(
    {"entity": {"domain": "sensor", "device_class": "power", "multiple": True}}
)
_POWER_SENSOR_SINGLE = selector(
    {"entity": {"domain": "sensor", "device_class": "power"}}
)


# Measured by calibration; only valid for the inverter it was measured on.
_CALIBRATION_KEYS = (
    CONF_W_PER_UNIT,
    CONF_CALIBRATION_CONFIDENCE,
    CONF_DERIVED_MAX_POWER_W,
    CONF_SETTLING_TIME_S,
    CONF_SETTLING_DOWN_S,
    CONF_SETTLING_UP_S,
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


def _optional_entity(key: str, defaults: dict[str, Any]) -> vol.Optional:
    """Optional entity field that can be left or made empty.

    As a default, the previous value would come back when the user clears the
    field, and an empty string is rejected by the entity selector.
    """
    return vol.Optional(key, description={"suggested_value": defaults.get(key) or None})


def _required_entity(key: str, defaults: dict[str, Any]) -> vol.Required:
    """Required entity field, pre-filled when there is a previous value."""
    if defaults.get(key):
        return vol.Required(key, default=defaults[key])
    return vol.Required(key)


def _main_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "Zero Grid")): str,
            vol.Required(
                CONF_GRID_IMPORT_SENSORS,
                default=defaults.get(CONF_GRID_IMPORT_SENSORS, []),
            ): _POWER_SENSOR_MULTI,
            vol.Required(
                CONF_GRID_EXPORT_SENSORS,
                default=defaults.get(CONF_GRID_EXPORT_SENSORS, []),
            ): _POWER_SENSOR_MULTI,
            vol.Optional(
                CONF_DEADBAND_W,
                default=defaults.get(CONF_DEADBAND_W, DEFAULT_DEADBAND_W),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 500,
                        "step": 1,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Optional(
                CONF_EWM_ALPHA,
                default=defaults.get(CONF_EWM_ALPHA, DEFAULT_EWM_ALPHA),
            ): selector({"number": {"min": 0.05, "max": 1.0, "step": 0.05}}),
            vol.Optional(
                CONF_GRID_TIMEOUT_S,
                default=defaults.get(CONF_GRID_TIMEOUT_S, DEFAULT_GRID_TIMEOUT_S),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 3600,
                        "step": 10,
                        "unit_of_measurement": "s",
                    }
                }
            ),
            vol.Optional(
                CONF_AGGRESSIVENESS,
                default=defaults.get(CONF_AGGRESSIVENESS, DEFAULT_AGGRESSIVENESS),
            ): selector(
                {
                    "select": {
                        "options": ["cautious", "normal", "fast"],
                        "translation_key": "aggressiveness",
                    }
                }
            ),
            vol.Optional(
                CONF_CONTROL_MODE,
                default=defaults.get(CONF_CONTROL_MODE, DEFAULT_CONTROL_MODE),
            ): selector(
                {
                    "select": {
                        "options": [
                            ControllerMode.ZERO_GRID,
                            ControllerMode.ZERO_IMPORT,
                            ControllerMode.ZERO_EXPORT,
                            ControllerMode.MAXIMIZE_EXPORT,
                            ControllerMode.MAXIMIZE_IMPORT,
                        ],
                        "translation_key": "control_mode",
                    }
                }
            ),
            vol.Optional(
                CONF_FAILSAFE_MODE,
                default=defaults.get(CONF_FAILSAFE_MODE, DEFAULT_FAILSAFE_MODE),
            ): selector(
                {
                    "select": {
                        "options": [FAILSAFE_MODE_MAXIMIZE, FAILSAFE_MODE_CURTAIL],
                        "translation_key": "failsafe_mode",
                    }
                }
            ),
        }
    )


def _array_type_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_ARRAY_NAME, default=defaults.get(CONF_ARRAY_NAME, "")
            ): str,
            vol.Required(
                CONF_OUTPUT_TYPE,
                default=defaults.get(CONF_OUTPUT_TYPE, OUTPUT_TYPE_PERCENT),
            ): selector(
                {
                    "select": {
                        "options": [
                            OUTPUT_TYPE_PERCENT,
                            OUTPUT_TYPE_WATT,
                            OUTPUT_TYPE_SWITCH,
                        ],
                        "translation_key": "output_type",
                    }
                }
            ),
        }
    )


def _array_numeric_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            _required_entity(CONF_SETPOINT_ENTITY, defaults): selector(
                {"entity": {"domain": ["number", "input_number"]}}
            ),
            _optional_entity(CONF_POWER_SENSOR_ENTITY, defaults): _POWER_SENSOR_SINGLE,
            vol.Required(
                CONF_SETPOINT_MIN,
                default=defaults.get(CONF_SETPOINT_MIN, DEFAULT_SETPOINT_MIN),
            ): selector({"number": {"min": 0, "max": 10000, "step": 1}}),
            vol.Required(
                CONF_SETPOINT_MAX,
                default=defaults.get(CONF_SETPOINT_MAX, DEFAULT_SETPOINT_MAX),
            ): selector({"number": {"min": 1, "max": 10000, "step": 1}}),
        }
    )


def _array_switch_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            _required_entity(CONF_SETPOINT_ENTITY, defaults): selector(
                {"entity": {"domain": "switch"}}
            ),
            vol.Required(
                CONF_SWITCH_ON_THRESHOLD_W,
                default=defaults.get(
                    CONF_SWITCH_ON_THRESHOLD_W, DEFAULT_SWITCH_ON_THRESHOLD_W
                ),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 10000,
                        "step": 10,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Required(
                CONF_SWITCH_OFF_THRESHOLD_W,
                default=defaults.get(
                    CONF_SWITCH_OFF_THRESHOLD_W, DEFAULT_SWITCH_OFF_THRESHOLD_W
                ),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 10000,
                        "step": 10,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Optional(
                CONF_SWITCH_DEBOUNCE_S,
                default=defaults.get(CONF_SWITCH_DEBOUNCE_S, DEFAULT_SWITCH_DEBOUNCE_S),
            ): selector(
                {
                    "number": {
                        "min": 5,
                        "max": 300,
                        "step": 5,
                        "unit_of_measurement": "s",
                    }
                }
            ),
        }
    )


def _battery_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "")): str,
            _required_entity(CONF_BATTERY_SENSOR, defaults): _POWER_SENSOR_SINGLE,
            vol.Required(
                CONF_BATTERY_MAX_CHARGE_W,
                default=defaults.get(
                    CONF_BATTERY_MAX_CHARGE_W, DEFAULT_BATTERY_MAX_CHARGE_W
                ),
            ): selector(
                {
                    "number": {
                        "min": 100,
                        "max": 50000,
                        "step": 100,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Required(
                CONF_BATTERY_MAX_DISCHARGE_W,
                default=defaults.get(
                    CONF_BATTERY_MAX_DISCHARGE_W, DEFAULT_BATTERY_MAX_DISCHARGE_W
                ),
            ): selector(
                {
                    "number": {
                        "min": 100,
                        "max": 50000,
                        "step": 100,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            _required_entity(CONF_BATTERY_SETPOINT_ENTITY, defaults): selector(
                {"entity": {"domain": ["number", "input_number"]}}
            ),
            _optional_entity(CONF_BATTERY_SCHEDULE_SENSOR, defaults): selector(
                {"entity": {"domain": "sensor", "device_class": "power"}}
            ),
            _optional_entity(CONF_BATTERY_SOC_SENSOR, defaults): selector(
                {"entity": {"domain": "sensor", "device_class": "battery"}}
            ),
            vol.Optional(
                CONF_BATTERY_MIN_SOC,
                default=defaults.get(CONF_BATTERY_MIN_SOC, DEFAULT_BATTERY_MIN_SOC),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 100,
                        "step": 1,
                        "unit_of_measurement": "%",
                    }
                }
            ),
            vol.Optional(
                CONF_BATTERY_MAX_SOC,
                default=defaults.get(CONF_BATTERY_MAX_SOC, DEFAULT_BATTERY_MAX_SOC),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 100,
                        "step": 1,
                        "unit_of_measurement": "%",
                    }
                }
            ),
        }
    )


# ---------------------------------------------------------------------------
# Array subentry flow
# ---------------------------------------------------------------------------


class ArraySubEntryFlow(config_entries.ConfigSubentryFlow):
    """Flow for adding or editing a PV array subentry."""

    def __init__(self) -> None:
        super().__init__()
        self._draft: dict[str, Any] = {}
        self._reconfigure_mode: bool = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 1 (add): name and output type."""
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get(CONF_ARRAY_NAME) or "").strip()
            if not name:
                errors[CONF_ARRAY_NAME] = "name_required"
            elif self._array_name_exists(name, current_id=None):
                errors[CONF_ARRAY_NAME] = "duplicate_name"
            if not errors:
                if user_input[CONF_OUTPUT_TYPE] != self._draft.get(CONF_OUTPUT_TYPE):
                    self._draft.pop(CONF_SETPOINT_ENTITY, None)
                self._draft.update(user_input, **{CONF_ARRAY_NAME: name})
                return await self._step_params()
        return self.async_show_form(
            step_id="user", data_schema=_array_type_schema(self._draft), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 1 (reconfigure): pre-filled name and output type."""
        self._reconfigure_mode = True
        subentry = self._get_reconfigure_subentry()
        if not self._draft:
            self._draft = dict(subentry.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get(CONF_ARRAY_NAME) or "").strip()
            if not name:
                errors[CONF_ARRAY_NAME] = "name_required"
            elif self._array_name_exists(name, current_id=subentry.subentry_id):
                errors[CONF_ARRAY_NAME] = "duplicate_name"
            if not errors:
                if user_input[CONF_OUTPUT_TYPE] != self._draft.get(CONF_OUTPUT_TYPE):
                    self._draft.pop(CONF_SETPOINT_ENTITY, None)
                self._draft.update(user_input, **{CONF_ARRAY_NAME: name})
                return await self._step_params()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_array_type_schema(self._draft),
            errors=errors,
        )

    async def async_step_numeric_params(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2a: numeric setpoint parameters."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if float(user_input[CONF_SETPOINT_MIN]) >= float(
                user_input[CONF_SETPOINT_MAX]
            ):
                errors[CONF_SETPOINT_MIN] = "min_gte_max"
            if not errors:
                self._draft.pop(CONF_POWER_SENSOR_ENTITY, None)
                self._draft.update(user_input)
                return self._finish()
        return self.async_show_form(
            step_id="numeric_params",
            data_schema=_array_numeric_schema({**self._draft, **(user_input or {})}),
            errors=errors,
        )

    async def async_step_switch_params(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2b: switch hysteresis parameters."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if float(user_input[CONF_SWITCH_OFF_THRESHOLD_W]) >= float(
                user_input[CONF_SWITCH_ON_THRESHOLD_W]
            ):
                errors[CONF_SWITCH_OFF_THRESHOLD_W] = "off_gte_on"
            if not errors:
                self._draft.update(user_input)
                return self._finish()
        return self.async_show_form(
            step_id="switch_params",
            data_schema=_array_switch_schema({**self._draft, **(user_input or {})}),
            errors=errors,
        )

    def _array_name_exists(self, name: str, current_id: str | None) -> bool:
        for se in self._get_entry().subentries.values():
            if se.subentry_type != ARRAY_SUBENTRY_TYPE:
                continue
            if se.subentry_id == current_id:
                continue
            if se.data.get(CONF_ARRAY_NAME, "").lower() == name.lower():
                return True
        return False

    async def _step_params(self) -> SubentryFlowResult:
        if self._draft.get(CONF_OUTPUT_TYPE) == OUTPUT_TYPE_SWITCH:
            return await self.async_step_switch_params()
        return await self.async_step_numeric_params()

    def _finish(self) -> SubentryFlowResult:
        data = dict(self._draft)
        if self._reconfigure_mode:
            previous = self._get_reconfigure_subentry().data
            if any(
                data.get(key) != previous.get(key)
                for key in (CONF_OUTPUT_TYPE, CONF_SETPOINT_ENTITY)
            ):
                # Another inverter or unit: the calibration no longer applies.
                for key in _CALIBRATION_KEYS:
                    data.pop(key, None)
        data.setdefault(CONF_W_PER_UNIT, DEFAULT_W_PER_UNIT)
        data.setdefault(CONF_CALIBRATION_CONFIDENCE, CALIBRATION_CONFIDENCE_ESTIMATED)
        if self._reconfigure_mode:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=data[CONF_ARRAY_NAME],
                data=data,
            )
        return self.async_create_entry(title=data[CONF_ARRAY_NAME], data=data)


# ---------------------------------------------------------------------------
# Battery subentry flow
# ---------------------------------------------------------------------------


class BatterySubEntryFlow(config_entries.ConfigSubentryFlow):
    """Flow for adding or editing a battery subentry."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Single step: all battery settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate(user_input, current_id=None)
            if not errors:
                name = user_input[CONF_NAME].strip()
                return self.async_create_entry(
                    title=name, data={**user_input, CONF_NAME: name}
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_battery_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Reconfigure: pre-filled battery settings."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate(user_input, current_id=subentry.subentry_id)
            if not errors:
                name = user_input[CONF_NAME].strip()
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    title=name,
                    data={**user_input, CONF_NAME: name},
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_battery_schema(
                dict(subentry.data) if user_input is None else user_input
            ),
            errors=errors,
        )

    def _validate(
        self, user_input: dict[str, Any], current_id: str | None
    ) -> dict[str, str]:
        name = str(user_input.get(CONF_NAME) or "").strip()
        if not name:
            return {CONF_NAME: "name_required"}
        if self._name_exists(name, current_id=current_id):
            return {CONF_NAME: "duplicate_name"}
        if float(user_input.get(CONF_BATTERY_MIN_SOC, DEFAULT_BATTERY_MIN_SOC)) >= (
            float(user_input.get(CONF_BATTERY_MAX_SOC, DEFAULT_BATTERY_MAX_SOC))
        ):
            return {CONF_BATTERY_MIN_SOC: "min_soc_gte_max"}
        return {}

    def _name_exists(self, name: str, current_id: str | None) -> bool:
        for se in self._get_entry().subentries.values():
            if se.subentry_type != BATTERY_SUBENTRY_TYPE:
                continue
            if se.subentry_id == current_id:
                continue
            if se.data.get(CONF_NAME, "").lower() == name.lower():
                return True
        return False


# ---------------------------------------------------------------------------
# Load subentry flow
# ---------------------------------------------------------------------------


def _load_type_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_LOAD_NAME, default=defaults.get(CONF_LOAD_NAME, "")): str,
            vol.Required(
                CONF_LOAD_TYPE,
                default=defaults.get(CONF_LOAD_TYPE, LOAD_TYPE_NUMERIC),
            ): selector(
                {
                    "select": {
                        "options": [LOAD_TYPE_NUMERIC, LOAD_TYPE_SWITCH],
                        "translation_key": "load_type",
                    }
                }
            ),
        }
    )


def _load_numeric_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            _required_entity(CONF_SETPOINT_ENTITY, defaults): selector(
                {"entity": {"domain": ["number", "input_number"]}}
            ),
            vol.Required(
                CONF_SETPOINT_MIN,
                default=defaults.get(CONF_SETPOINT_MIN, DEFAULT_SETPOINT_MIN),
            ): selector({"number": {"min": 0, "max": 10000, "step": 1}}),
            vol.Required(
                CONF_SETPOINT_MAX,
                default=defaults.get(CONF_SETPOINT_MAX, DEFAULT_SETPOINT_MAX),
            ): selector({"number": {"min": 1, "max": 10000, "step": 1}}),
            vol.Required(
                CONF_W_PER_UNIT,
                default=defaults.get(CONF_W_PER_UNIT, DEFAULT_W_PER_UNIT),
            ): selector(
                {
                    "number": {
                        "min": 1,
                        "max": 100000,
                        "step": 1,
                        "unit_of_measurement": "W/unit",
                    }
                }
            ),
            vol.Optional(
                CONF_LOAD_ABSOLUTE_MIN_W,
                default=defaults.get(CONF_LOAD_ABSOLUTE_MIN_W, 0),
            ): selector(
                {
                    "number": {
                        "min": 0,
                        "max": 100000,
                        "step": 10,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Optional(
                CONF_SETTLING_TIME_S,
                default=defaults.get(CONF_SETTLING_TIME_S, DEFAULT_SETTLING_TIME_S),
            ): selector(
                {
                    "number": {
                        "min": 5,
                        "max": 300,
                        "step": 5,
                        "unit_of_measurement": "s",
                    }
                }
            ),
            _optional_entity(CONF_POWER_SENSOR_ENTITY, defaults): _POWER_SENSOR_SINGLE,
            vol.Optional(
                CONF_LOAD_PRIORITY,
                default=defaults.get(CONF_LOAD_PRIORITY, DEFAULT_LOAD_PRIORITY),
            ): selector({"number": {"min": 1, "max": 100, "step": 1}}),
        }
    )


def _load_switch_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            _required_entity(CONF_SETPOINT_ENTITY, defaults): selector(
                {"entity": {"domain": ["switch", "input_boolean"]}}
            ),
            vol.Required(
                CONF_LOAD_POWER_W,
                default=defaults.get(CONF_LOAD_POWER_W, 0),
            ): selector(
                {
                    "number": {
                        "min": 1,
                        "max": 100000,
                        "step": 10,
                        "unit_of_measurement": "W",
                    }
                }
            ),
            vol.Optional(
                CONF_SWITCH_DEBOUNCE_S,
                default=defaults.get(CONF_SWITCH_DEBOUNCE_S, DEFAULT_LOAD_DEBOUNCE_S),
            ): selector(
                {
                    "number": {
                        "min": 5,
                        "max": 300,
                        "step": 5,
                        "unit_of_measurement": "s",
                    }
                }
            ),
            vol.Optional(
                CONF_LOAD_PRIORITY,
                default=defaults.get(CONF_LOAD_PRIORITY, DEFAULT_LOAD_PRIORITY),
            ): selector({"number": {"min": 1, "max": 100, "step": 1}}),
        }
    )


class LoadSubEntryFlow(config_entries.ConfigSubentryFlow):
    """Flow for adding or editing a controllable load subentry."""

    def __init__(self) -> None:
        super().__init__()
        self._draft: dict[str, Any] = {}
        self._reconfigure_mode: bool = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 1 (add): name and load type."""
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get(CONF_LOAD_NAME) or "").strip()
            if not name:
                errors[CONF_LOAD_NAME] = "name_required"
            elif self._load_name_exists(name, current_id=None):
                errors[CONF_LOAD_NAME] = "duplicate_name"
            if not errors:
                if user_input[CONF_LOAD_TYPE] != self._draft.get(CONF_LOAD_TYPE):
                    self._draft.pop(CONF_SETPOINT_ENTITY, None)
                self._draft.update(user_input, **{CONF_LOAD_NAME: name})
                return await self._step_params()
        return self.async_show_form(
            step_id="user", data_schema=_load_type_schema(self._draft), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 1 (reconfigure): pre-filled name and load type."""
        self._reconfigure_mode = True
        subentry = self._get_reconfigure_subentry()
        if not self._draft:
            self._draft = dict(subentry.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get(CONF_LOAD_NAME) or "").strip()
            if not name:
                errors[CONF_LOAD_NAME] = "name_required"
            elif self._load_name_exists(name, current_id=subentry.subentry_id):
                errors[CONF_LOAD_NAME] = "duplicate_name"
            if not errors:
                if user_input[CONF_LOAD_TYPE] != self._draft.get(CONF_LOAD_TYPE):
                    self._draft.pop(CONF_SETPOINT_ENTITY, None)
                self._draft.update(user_input, **{CONF_LOAD_NAME: name})
                return await self._step_params()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_load_type_schema(self._draft),
            errors=errors,
        )

    async def async_step_numeric_params(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2a: numeric load parameters."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if float(user_input[CONF_SETPOINT_MIN]) >= float(
                user_input[CONF_SETPOINT_MAX]
            ):
                errors[CONF_SETPOINT_MIN] = "min_gte_max"
            if not errors:
                self._draft.pop(CONF_POWER_SENSOR_ENTITY, None)
                self._draft.update(user_input)
                if not self._draft.get(CONF_LOAD_ABSOLUTE_MIN_W):
                    # 0 means "not used"
                    self._draft.pop(CONF_LOAD_ABSOLUTE_MIN_W, None)
                return self._finish()
        return self.async_show_form(
            step_id="numeric_params",
            data_schema=_load_numeric_schema({**self._draft, **(user_input or {})}),
            errors=errors,
        )

    async def async_step_switch_params(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2b: switch load parameters."""
        if user_input is not None:
            self._draft.update(user_input)
            return self._finish()
        return self.async_show_form(
            step_id="switch_params",
            data_schema=_load_switch_schema(self._draft),
        )

    def _load_name_exists(self, name: str, current_id: str | None) -> bool:
        for se in self._get_entry().subentries.values():
            if se.subentry_type != LOAD_SUBENTRY_TYPE:
                continue
            if se.subentry_id == current_id:
                continue
            if se.data.get(CONF_LOAD_NAME, "").lower() == name.lower():
                return True
        return False

    async def _step_params(self) -> SubentryFlowResult:
        if self._draft.get(CONF_LOAD_TYPE) == LOAD_TYPE_SWITCH:
            return await self.async_step_switch_params()
        return await self.async_step_numeric_params()

    def _finish(self) -> SubentryFlowResult:
        data = dict(self._draft)
        if self._reconfigure_mode:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=data[CONF_LOAD_NAME],
                data=data,
            )
        return self.async_create_entry(title=data[CONF_LOAD_NAME], data=data)


# ---------------------------------------------------------------------------
# Main config flow (must come after subentry flow class definitions)
# ---------------------------------------------------------------------------


class ZeroGridConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Setup wizard for Zero Grid Controller."""

    VERSION = 1
    MINOR_VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[config_entries.ConfigSubentryFlow]]:
        """Return supported subentry flow handlers."""
        return {
            ARRAY_SUBENTRY_TYPE: ArraySubEntryFlow,
            BATTERY_SUBENTRY_TYPE: BatterySubEntryFlow,
            LOAD_SUBENTRY_TYPE: LoadSubEntryFlow,
        }

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_GRID_IMPORT_SENSORS) and not user_input.get(
                CONF_GRID_EXPORT_SENSORS
            ):
                errors["base"] = "no_sensors"
            if not errors:
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data=user_input,
                )
        return self.async_show_form(
            step_id="user",
            data_schema=_main_schema(user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> ZeroGridOptionsFlow:
        return ZeroGridOptionsFlow(config_entry)


class ZeroGridOptionsFlow(config_entries.OptionsFlow):
    """Options flow: edit main settings."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        defaults = {**self._config_entry.data, **self._config_entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_GRID_IMPORT_SENSORS) and not user_input.get(
                CONF_GRID_EXPORT_SENSORS
            ):
                errors["base"] = "no_sensors"
            if not errors:
                # Keep what this form does not show, above all that the
                # controller was switched off. Gains follow the aggressiveness.
                hidden = {
                    key: value
                    for key, value in self._config_entry.options.items()
                    if key not in (CONF_KP, CONF_KI)
                }
                return self.async_create_entry(data={**hidden, **user_input})
        return self.async_show_form(
            step_id="init",
            data_schema=_main_schema(user_input or defaults),
            errors=errors,
        )
