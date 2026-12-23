"""Fail-safe behaviour with real service calls and a plant in the loop.

Nothing inside the integration is mocked except the monotonic clock: setpoints
go through Home Assistant services to a small simulated inverter and battery.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zero_grid_controller.array import (
    ArrayConfig,
    array_config_from_subentry,
)
from custom_components.zero_grid_controller.battery import BatteryConfig
from custom_components.zero_grid_controller.const import (
    DOMAIN,
    FAILSAFE_MODE_CURTAIL,
    GRID_UNAVAILABLE_TOLERANCE_CYCLES,
    STATUS_ACTIVE,
    STATUS_DISABLED,
)
from custom_components.zero_grid_controller.coordinator import ZeroGridCoordinator
from custom_components.zero_grid_controller.pid import PIDController

START = datetime(2026, 6, 1, 10, tzinfo=UTC)
CYCLE_S = 5


class Plant:
    """House, PV inverter (first-order lag) and battery behind HA entities."""

    def __init__(
        self,
        hass,
        freezer,
        *,
        load_w: float = 500.0,
        sun_w: float = 5000.0,
        meter_interval_s: int = 5,
        inverter_lag_s: float = 5.0,
    ) -> None:
        self.hass = hass
        self.freezer = freezer
        self.load_w = load_w
        self.sun_w = sun_w
        self.meter_interval_s = meter_interval_s
        self.inverter_lag_s = inverter_lag_s
        self.meter_alive = True
        self.t = 1000
        self.limit = 100.0
        self.pv_w = min(sun_w, 5000.0)
        self.battery_w = 0.0
        self.switch_on = True
        self.writes: list[tuple[str, object]] = []
        self.trace: list[float] = []

        async def set_value(call) -> None:
            entity_id = call.data["entity_id"]
            entity_id = entity_id if isinstance(entity_id, str) else entity_id[0]
            value = float(call.data["value"])
            self.writes.append((entity_id, value))
            if entity_id == "number.limit":
                self.limit = value
            else:
                self.battery_w = value
            hass.states.async_set(entity_id, str(value))

        async def switch(call) -> None:
            self.switch_on = call.service == "turn_on"
            self.writes.append(("switch.pv", call.service))
            hass.states.async_set("switch.pv", "on" if self.switch_on else "off")

        hass.services.async_register("number", "set_value", set_value)
        hass.services.async_register("switch", "turn_on", switch)
        hass.services.async_register("switch", "turn_off", switch)
        freezer.move_to(START + timedelta(seconds=self.t))
        hass.states.async_set("number.limit", "100")
        hass.states.async_set("number.battery", "0")
        hass.states.async_set("switch.pv", "on")
        self.publish()

    @property
    def grid_w(self) -> float:
        return self.load_w - self.pv_w - self.battery_w

    def publish(self) -> None:
        grid = self.grid_w
        for entity_id, value in (
            ("sensor.grid_import", max(0.0, grid)),
            ("sensor.grid_export", max(0.0, -grid)),
            ("sensor.pv", self.pv_w),
            ("sensor.battery", self.battery_w),
        ):
            self.hass.states.async_set(entity_id, str(value))

    def advance(self) -> None:
        """Run the plant for one control cycle, second by second."""
        for _ in range(CYCLE_S):
            self.t += 1
            self.freezer.move_to(START + timedelta(seconds=self.t))
            target = min(self.sun_w, self.limit * 50.0)
            self.pv_w += (target - self.pv_w) / self.inverter_lag_s
            if self.meter_alive and self.t % self.meter_interval_s == 0:
                self.publish()

    async def run(self, coordinator, seconds: int) -> None:
        clock = type("Clock", (), {"monotonic": staticmethod(lambda: float(self.t))})
        with patch("custom_components.zero_grid_controller.control_engine.time", clock):
            for _ in range(seconds // CYCLE_S):
                self.advance()
                result = await coordinator._async_update_data()
                coordinator.data = result
                self.trace.append(self.grid_w)


def _array(**kwargs) -> ArrayConfig:
    return ArrayConfig(
        **{
            "name": "Roof",
            "output_type": "percent",
            "setpoint_entity": "number.limit",
            "w_per_unit": 50.0,
            "calibration_confidence": "measured",
            "setpoint_min": 0.0,
            "setpoint_max": 100.0,
            "settling_time_s": 15,
            "power_sensor_entity": "sensor.pv",
            **kwargs,
        }
    )


def _switch_array() -> ArrayConfig:
    return array_config_from_subentry(
        "sw",
        {
            "array_name": "Shed",
            "output_type": "switch",
            "setpoint_entity": "switch.pv",
            # Left over from an earlier numeric configuration.
            "setpoint_min": 10.0,
            "setpoint_max": 80.0,
        },
    )


def _battery(**kwargs) -> BatteryConfig:
    return BatteryConfig(
        subentry_id="b",
        name="Battery",
        sensor_entity="sensor.battery",
        max_charge_w=3000.0,
        max_discharge_w=3000.0,
        setpoint_entity="number.battery",
        **kwargs,
    )


def _coordinator(hass, *, arrays=(), batteries=(), **data) -> ZeroGridCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "ZGC",
            "grid_import_sensors": ["sensor.grid_import"],
            "grid_export_sensors": ["sensor.grid_export"],
            **data,
        },
    )
    entry.add_to_hass(hass)
    coordinator = ZeroGridCoordinator(hass, entry)
    coordinator.arrays = list(arrays)
    coordinator.batteries = list(batteries)
    return coordinator


# ---------------------------------------------------------------------------
# Loop stability
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("aggressiveness", ["cautious", "normal", "fast"])
@pytest.mark.parametrize("meter_interval_s", [5, 10, 30, 60])
async def test_loop_settles_after_a_load_step(
    hass, freezer, aggressiveness, meter_interval_s
):
    """The grid settles near 0 W, also behind a meter that reports slowly."""
    plant = Plant(hass, freezer, meter_interval_s=meter_interval_s)
    coordinator = _coordinator(hass, arrays=[_array()], aggressiveness=aggressiveness)
    await plant.run(coordinator, 600)
    assert max(map(abs, plant.trace[-24:])) <= 55, "first step did not settle"

    plant.load_w = 1500.0
    plant.writes.clear()
    await plant.run(coordinator, 600)

    # One setpoint unit is 50 W.
    assert max(map(abs, plant.trace[-24:])) <= 55, "second step did not settle"
    assert len(plant.writes) <= 20


@pytest.mark.parametrize("fast_battery_sensor", [False, True])
@pytest.mark.parametrize("meter_interval_s", [5, 10, 30, 60])
async def test_curtailed_pv_is_recovered_into_the_battery(
    hass, freezer, meter_interval_s, fast_battery_sensor
):
    """The battery takes all it can, also behind a meter that reports slowly."""
    plant = Plant(hass, freezer, meter_interval_s=meter_interval_s)
    coordinator = _coordinator(hass, arrays=[_array()], batteries=[_battery()])
    advance = plant.advance

    def advance_with_battery_sensor() -> None:
        advance()
        hass.states.async_set("sensor.battery", str(plant.battery_w))

    if fast_battery_sensor:
        plant.advance = advance_with_battery_sensor
    await plant.run(coordinator, 2700)

    assert plant.battery_w == pytest.approx(-3000.0, abs=50)
    assert max(map(abs, plant.trace[-60:])) <= 50


@pytest.mark.parametrize("meter_interval_s", [5, 30, 60])
async def test_battery_that_does_not_respond_does_not_block_curtailment(
    hass, freezer, meter_interval_s
):
    plant = Plant(hass, freezer, meter_interval_s=meter_interval_s)
    coordinator = _coordinator(hass, arrays=[_array()], batteries=[_battery()])

    async def ignore(call) -> None:
        if "number.limit" in call.data["entity_id"]:
            plant.limit = float(call.data["value"])
            hass.states.async_set("number.limit", str(plant.limit))

    hass.services.async_register("number", "set_value", ignore)
    await plant.run(coordinator, 900)
    # PV recovery keeps trying the battery with steps of 200 W.
    assert max(map(abs, plant.trace[-24:])) <= 200


def _export_issue(hass):
    issues = ir.async_get(hass).issues
    return next((i for _, i in issues if i.startswith("export_sensor_missing")), None)


async def test_missing_export_sensor_is_reported(hass, freezer):
    """5 kW sun and an import-only meter: the controller sees 0 W."""
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_array()], grid_export_sensors=[])
    await plant.run(coordinator, 590)
    assert _export_issue(hass) is None
    await plant.run(coordinator, 30)
    assert _export_issue(hass) is not None
    assert plant.limit == 100.0

    # Solved by filling in the export sensor
    hass.config_entries.async_update_entry(
        coordinator._entry,
        data={**coordinator._entry.data, "grid_export_sensors": ["sensor.grid_export"]},
    )
    coordinator.reload_config()
    assert _export_issue(hass) is None


@pytest.mark.parametrize("mode", ["zero_import", "maximize_export"])
async def test_no_export_warning_when_export_is_allowed(hass, freezer, mode):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(
        hass, arrays=[_array()], grid_export_sensors=[], control_mode=mode
    )
    await plant.run(coordinator, 1800)
    assert _export_issue(hass) is None


@pytest.mark.parametrize("sun", ["above_horizon", "below_horizon", None])
async def test_missing_export_sensor_without_a_measured_array(hass, freezer, sun):
    if sun:
        hass.states.async_set("sun.sun", sun)
    plant = Plant(hass, freezer)
    array = _array(power_sensor_entity=None)
    coordinator = _coordinator(hass, arrays=[array], grid_export_sensors=[])
    await plant.run(coordinator, 1200)
    assert (_export_issue(hass) is not None) is (sun == "above_horizon")


async def test_net_meter_needs_no_export_sensor(hass, freezer):
    """Also not when it stays at exactly 0 W later on."""
    plant = Plant(hass, freezer)
    coordinator = _coordinator(
        hass,
        arrays=[_array()],
        grid_import_sensors=["sensor.grid_net"],
        grid_export_sensors=[],
        grid_timeout_s=0,
    )
    hass.states.async_set("sensor.grid_net", "0")
    await plant.run(coordinator, 700)
    assert _export_issue(hass) is not None

    hass.states.async_set("sensor.grid_net", "-1")
    await plant.run(coordinator, 5)
    assert _export_issue(hass) is None
    hass.states.async_set("sensor.grid_net", "0")
    await plant.run(coordinator, 1200)
    assert _export_issue(hass) is None


@pytest.mark.parametrize(("sun_w", "load_w"), [(0.0, 0.0), (400.0, 500.0)])
async def test_no_export_warning_at_night_or_with_import(hass, freezer, sun_w, load_w):
    plant = Plant(hass, freezer, sun_w=sun_w, load_w=load_w)
    coordinator = _coordinator(hass, arrays=[_array()], grid_export_sensors=[])
    await plant.run(coordinator, 1800)
    assert _export_issue(hass) is None


async def test_curtailing_starts_at_the_actual_output(hass, freezer):
    """With 1 kW of sun a 5 kW limit has to come down to 500 W at once."""
    plant = Plant(hass, freezer, sun_w=1000.0)
    coordinator = _coordinator(hass, arrays=[_array()])
    await plant.run(coordinator, 5)
    assert plant.limit == 10.0
    await plant.run(coordinator, 115)
    assert max(map(abs, plant.trace[-6:])) <= 50


async def test_estimated_gain_follows_the_measured_output(hass, freezer):
    """The default 10 W/unit on a 5 kW inverter must not make the loop hunt."""
    plant = Plant(hass, freezer)
    array = _array(w_per_unit=10.0, calibration_confidence="estimated")
    coordinator = _coordinator(hass, arrays=[array])
    await plant.run(coordinator, 600)
    assert array.w_per_unit == pytest.approx(50.0, rel=0.01)
    assert max(map(abs, plant.trace[-24:])) <= 50


def test_watt_arrays_default_to_one_watt_per_unit():
    """A setpoint in Watt is 1 W/unit, whatever default the flow stored."""
    data = {"setpoint_entity": "number.x", "output_type": "watt", "w_per_unit": 10.0}
    assert array_config_from_subentry("x", data).w_per_unit == 1.0
    data["calibration_confidence"] = "measured"
    assert array_config_from_subentry("x", data).w_per_unit == 10.0


def test_saturated_integrator_can_still_unwind():
    """A frozen integral that cancels the error must not stay there for good."""
    pid = PIDController(0.5, 0.01, 0.0, output_min=-5000.0, output_max=5000.0)
    pid.set_integral(6000.0)
    for _ in range(20):
        pid.freeze_integrator(allow_unwind=True)
        output = pid.compute(150.0, 5.0)  # error -150 W: exporting
    assert output <= -50.0

    pid.set_integral(6000.0)
    pid.freeze_integrator()
    pid.compute(150.0, 5.0)
    assert pid.integral == 6000.0


# ---------------------------------------------------------------------------
# Bad and missing measurements
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
async def test_non_finite_reading_does_not_poison_the_filter(hass, freezer, bad):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_array()])
    await plant.run(coordinator, 300)
    hass.states.async_set("sensor.grid_import", bad)
    await coordinator._async_update_data()
    await plant.run(coordinator, 300)
    assert coordinator.data.status != STATUS_DISABLED
    assert abs(plant.trace[-1]) <= 50


async def test_frozen_meter_enters_the_safe_state(hass, freezer):
    """A meter that keeps its last value but stops reporting is unavailable."""
    plant = Plant(hass, freezer)
    coordinator = _coordinator(
        hass, arrays=[_array()], failsafe_mode=FAILSAFE_MODE_CURTAIL
    )
    await plant.run(coordinator, 300)
    plant.meter_alive = False
    await plant.run(coordinator, 400)
    assert coordinator.data.status == STATUS_DISABLED
    assert plant.limit == 0.0

    plant.meter_alive = True
    await plant.run(coordinator, 300)
    assert coordinator.data.status != STATUS_DISABLED
    assert abs(plant.trace[-1]) <= 50


async def test_frozen_meter_check_can_be_turned_off(hass, freezer):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_array()], grid_timeout_s=0)
    await plant.run(coordinator, 60)
    plant.meter_alive = False
    await plant.run(coordinator, 600)
    assert coordinator.data.status != STATUS_DISABLED


async def test_one_quiet_sensor_is_not_a_frozen_meter(hass, freezer):
    """The export sensor may stay at 0 W all night while import reports."""
    plant = Plant(hass, freezer, sun_w=0.0)
    coordinator = _coordinator(hass)
    plant.publish = lambda: hass.states.async_set("sensor.grid_import", "300")
    await plant.run(coordinator, 900)
    assert coordinator.data.status == STATUS_ACTIVE


async def test_soc_limit_survives_an_unavailable_sensor(hass, freezer):
    """An empty battery is not discharged because its SoC sensor drops out."""
    plant = Plant(hass, freezer, sun_w=0.0)
    coordinator = _coordinator(
        hass, batteries=[_battery(soc_sensor_entity="sensor.soc")]
    )
    hass.states.async_set("sensor.soc", "10")
    await plant.run(coordinator, 60)
    hass.states.async_set("sensor.soc", "unavailable")
    await plant.run(coordinator, 60)
    assert plant.battery_w == 0.0


# ---------------------------------------------------------------------------
# Safe state
# ---------------------------------------------------------------------------


async def test_safe_state_writes_once_and_logs_failures_once(hass, freezer, caplog):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_array()], batteries=[_battery()])
    await plant.run(coordinator, 60)
    coordinator.set_enabled(False)
    await plant.run(coordinator, CYCLE_S)
    plant.writes.clear()
    await plant.run(coordinator, 60)
    assert plant.writes == []

    hass.states.async_set("number.limit", "unavailable")
    caplog.clear()
    await plant.run(coordinator, 60)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1


async def test_safe_state_is_reached_within_one_step_of_the_entity(hass, freezer):
    """90 W is not 0 W, also when the number entity has a step of 100 W."""
    plant = Plant(hass, freezer)
    coordinator = _coordinator(
        hass,
        arrays=[_array(output_type="watt", setpoint_max=5000.0, w_per_unit=1.0)],
        batteries=[_battery()],
        failsafe_mode=FAILSAFE_MODE_CURTAIL,
    )
    for entity_id in ("number.limit", "number.battery"):
        hass.states.async_set(entity_id, "90", {"step": 100})
    coordinator.set_enabled(False)
    await plant.run(coordinator, CYCLE_S)
    assert sorted(plant.writes) == [("number.battery", 0.0), ("number.limit", 0.0)]


async def test_scheduled_battery_resumes_after_the_safe_state(hass, freezer):
    """The safe state zeroes the battery; the engine has to know that."""
    plant = Plant(hass, freezer, sun_w=0.0, load_w=0.0)
    coordinator = _coordinator(
        hass, batteries=[_battery(schedule_sensor_entity="sensor.schedule")]
    )
    hass.states.async_set("sensor.schedule", "-1000")
    plant.publish = lambda: [
        hass.states.async_set("sensor.grid_import", "0"),
        hass.states.async_set("sensor.grid_export", "0"),
        hass.states.async_set("sensor.battery", str(plant.battery_w)),
    ]
    await plant.run(coordinator, 60)
    assert plant.battery_w == pytest.approx(-1000.0)
    coordinator.set_enabled(False)
    await plant.run(coordinator, 10)
    assert plant.battery_w == 0.0
    coordinator.set_enabled(True)
    await plant.run(coordinator, 10)
    assert plant.battery_w == pytest.approx(-1000.0)


async def test_schedule_is_followed_while_the_grid_is_balanced(hass, freezer):
    plant = Plant(hass, freezer, sun_w=0.0, load_w=0.0)
    coordinator = _coordinator(
        hass, batteries=[_battery(schedule_sensor_entity="sensor.schedule")]
    )
    hass.states.async_set("sensor.schedule", "0")
    await plant.run(coordinator, 30)
    hass.states.async_set("sensor.schedule", "-2000")
    await plant.run(coordinator, CYCLE_S)
    assert plant.battery_w < -1900.0


async def test_curtail_failsafe_turns_switch_arrays_off(hass, freezer):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(
        hass, arrays=[_switch_array()], failsafe_mode=FAILSAFE_MODE_CURTAIL
    )
    hass.states.async_set("sensor.grid_import", "unavailable")
    plant.meter_alive = False
    await plant.run(coordinator, CYCLE_S * (GRID_UNAVAILABLE_TOLERANCE_CYCLES + 1))
    assert plant.switch_on is False


# ---------------------------------------------------------------------------
# Actuators that do not do what they were told
# ---------------------------------------------------------------------------


async def test_unavailable_switch_array_is_retried(hass, freezer):
    """A switch that missed "off" must not be recorded as off."""
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_switch_array()])
    hass.states.async_set("switch.pv", "unavailable")
    coordinator._engine.current_setpoints["Shed"] = 100.0
    await plant.run(coordinator, 30)
    hass.states.async_set("switch.pv", "on")
    await plant.run(coordinator, 60)
    assert plant.switch_on is False


async def test_inverter_that_forgets_its_limit_gets_it_again(hass, freezer):
    """After an inverter restart the limit is back at 100 %."""
    plant = Plant(hass, freezer, load_w=0.0)
    coordinator = _coordinator(hass, arrays=[_array()])
    await plant.run(coordinator, 300)
    assert plant.limit == 0.0
    plant.limit = 100.0
    hass.states.async_set("number.limit", "100")
    await plant.run(coordinator, 120)
    assert plant.limit == 0.0
    assert abs(plant.trace[-1]) <= 50


async def test_refused_setpoint_is_adopted(hass, freezer):
    """A device that keeps its own value is not written to for ever."""
    plant = Plant(hass, freezer, sun_w=0.0, load_w=0.0)
    coordinator = _coordinator(hass, arrays=[_array()])
    await plant.run(coordinator, 10)
    await coordinator._actuators.write_setpoint(coordinator.arrays[0], 60.0)
    coordinator._engine.current_setpoints["Roof"] = 60.0
    plant.writes.clear()

    for _ in range(40):
        await plant.run(coordinator, CYCLE_S)
        hass.states.async_set("number.limit", "80")

    assert plant.writes == [("number.limit", 60.0)]
    assert coordinator._engine.current_setpoints["Roof"] == 80.0


async def test_hanging_service_does_not_block_the_loop(hass):
    """No frozen clock here: it would freeze the event loop's timeout as well."""
    coordinator = _coordinator(hass, arrays=[_array()], ewm_alpha=1.0)
    hass.states.async_set("sensor.grid_import", "0")
    hass.states.async_set("sensor.grid_export", "2000")
    hass.states.async_set("number.limit", "100")

    async def hang(_call) -> None:
        await asyncio.Event().wait()

    hass.services.async_register("number", "set_value", hang)
    with patch(
        "custom_components.zero_grid_controller.actuator_manager.SERVICE_CALL_TIMEOUT_S",
        0.01,
    ):
        await asyncio.wait_for(coordinator._async_update_data(), timeout=5)
    assert coordinator._engine.current_setpoints["Roof"] == 100.0


# ---------------------------------------------------------------------------
# Calibration and lifecycle
# ---------------------------------------------------------------------------


async def test_safe_state_stops_a_running_calibration(hass, freezer):
    plant = Plant(hass, freezer)
    coordinator = _coordinator(hass, arrays=[_array()])
    task = hass.async_create_task(coordinator.start_calibration())
    await asyncio.sleep(0)
    assert coordinator._calibrator is not None
    hass.states.async_set("sensor.grid_import", "unavailable")
    plant.meter_alive = False
    await plant.run(coordinator, CYCLE_S)
    assert coordinator._calibrator._abort is True
    await coordinator.async_stop_calibration()
    assert task.cancelled()
    assert plant.limit == 100.0


def _entry_with_array(**kwargs) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "name": "ZGC",
            "grid_import_sensors": ["sensor.grid_import"],
            "grid_export_sensors": ["sensor.grid_export"],
        },
        subentries_data=(
            {
                "subentry_id": "roof",
                "subentry_type": "array",
                "title": "Roof",
                "unique_id": None,
                "data": {"array_name": "Roof", "setpoint_entity": "number.limit"},
            },
        ),
        **kwargs,
    )


async def _set_limit(hass, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.limit", "value": value}, True
    )


@pytest.mark.parametrize("how", ["disable", "remove", "reload"])
async def test_actuators_are_released_when_the_entry_goes(hass, freezer, how):
    """Without a controller a curtailed inverter would stay curtailed."""
    plant = Plant(hass, freezer, load_w=5000.0)
    entry = _entry_with_array()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.services.async_register(
        "number",
        "set_value",
        lambda call: (
            hass.states.async_set("number.limit", str(call.data["value"])),
            setattr(plant, "limit", float(call.data["value"])),
        ),
    )
    await _set_limit(hass, 20.0)

    if how == "disable":
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    elif how == "remove":
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert plant.limit == (20.0 if how == "reload" else 100.0)
