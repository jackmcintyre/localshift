"""The demand peak sensor's wiring (issue #1419). All numbers are made up."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localshift.const import (
    CONF_BILLING_RESET_DAY,
    CONF_DEMAND_RATE,
    CONF_DEMAND_WINDOW_END,
    CONF_DEMAND_WINDOW_START,
    CONF_GRID_IMPORT_METER,
)
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.sensors import demand
from custom_components.localshift.sensors.demand import DemandPeakSensor

METER = "sensor.test_grid_imported"


class FakeStore:
    saved: dict = {}

    def __init__(self, _hass, _version, key):
        self.key = key

    async def async_load(self):
        return FakeStore.saved.get(self.key)

    async def async_save(self, data):
        FakeStore.saved[self.key] = data

    def async_delay_save(self, data_func, _delay):
        FakeStore.saved[self.key] = data_func()


class House:
    """A mock hass importing 3 kW from 16:50 to 17:40.

    Its meter reports every five minutes and runs 150 seconds behind.
    """

    def __init__(self, unit="kWh", options=None):
        self.clock = datetime(2026, 6, 10, 16, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
        self.unit = unit
        self.state = None
        self.hass = MagicMock()
        self.hass.states.get = lambda entity_id: (
            self.state if entity_id == METER else None
        )
        self.entry = MagicMock()
        self.entry.entry_id = "entry"
        self.entry.options = {
            CONF_GRID_IMPORT_METER: METER,
            CONF_DEMAND_WINDOW_START: "15:00:00",
            CONF_DEMAND_WINDOW_END: "21:00:00",
            **(options or {}),
        }
        self.coordinator = MagicMock()
        self.coordinator.data = SimpleNamespace(general_forecast=[])

    def kwh(self, now):
        start = now.replace(hour=16, minute=50, second=0)
        end = now.replace(hour=17, minute=40, second=0)
        return 3 * max((min(now, end) - start).total_seconds(), 0) / 3600

    def report(self, value=None):
        scale = {"Wh": 1000, "kWh": 1, "MWh": 0.001}.get(self.unit, 1)
        self.state = SimpleNamespace(
            state=str(self.kwh(self.clock - timedelta(seconds=150)) * scale)
            if value is None
            else value,
            last_reported=self.clock.astimezone(UTC),
            attributes={"unit_of_measurement": self.unit},
        )

    async def sensor(self):
        entity = DemandPeakSensor(self.coordinator, self.entry)
        entity.hass = self.hass
        entity.async_write_ha_state = MagicMock()
        await entity.async_added_to_hass()
        return entity

    def run(self, entity, until="19:00"):
        hour, minute = map(int, until.split(":"))
        end = self.clock.replace(hour=hour, minute=minute)
        while self.clock < end:
            self.clock += timedelta(minutes=1)
            if self.clock.minute % 5 == 0:
                self.report()
            entity._handle_tick(self.clock.astimezone(UTC))


@pytest.fixture(autouse=True)
def fakes():
    FakeStore.saved = {}
    with (
        patch.object(demand, "Store", FakeStore),
        patch.object(demand, "async_track_time_interval", MagicMock()),
    ):
        yield


@pytest.fixture
def house():
    house = House()
    with patch.object(demand.dt_util, "utcnow", lambda: house.clock.astimezone(UTC)):
        yield house


async def test_shows_the_peak_half_hour_and_no_cost_without_a_rate(house):
    entity = await house.sensor()
    house.run(entity)

    assert entity.native_value == pytest.approx(3.0, abs=0.1)
    attrs = entity.extra_state_attributes
    assert attrs["half_hour_start"].startswith("2026-06-10T17:00:00")
    assert attrs["billing_period_start"] == "2026-06-01"
    assert attrs["peak_is_lower_bound"] is False
    assert attrs["meter_entity"] == METER
    assert "estimated_cost" not in attrs


async def test_cost_is_rate_times_peak_times_days(house):
    house.entry.options[CONF_DEMAND_RATE] = 20.0
    entity = await house.sensor()
    house.run(entity)

    # 3 kW x 20 c/kW/day x 30 days = $18
    assert entity.extra_state_attributes["estimated_cost"] == pytest.approx(
        18.0, abs=0.6
    )


async def test_reset_day_comes_from_the_settings(house):
    house.entry.options[CONF_BILLING_RESET_DAY] = 5.0
    entity = await house.sensor()
    assert entity.extra_state_attributes["billing_period_start"] == "2026-06-05"


@pytest.mark.parametrize("unit", ["Wh", "MWh"])
async def test_other_energy_units(unit):
    house = House(unit=unit)
    with patch.object(demand.dt_util, "utcnow", lambda: house.clock.astimezone(UTC)):
        entity = await house.sensor()
        house.run(entity)
    assert entity.native_value == pytest.approx(3.0, abs=0.1)


async def test_no_meter_configured_is_unknown_and_guesses_nothing(house):
    del house.entry.options[CONF_GRID_IMPORT_METER]
    entity = await house.sensor()
    house.run(entity)

    assert entity.native_value is None
    assert entity.extra_state_attributes == {"meter_entity": None}
    assert FakeStore.saved == {}


@pytest.mark.parametrize("state", ["unavailable", "unknown", "nan", "soon"])
async def test_an_unreadable_meter_gives_no_number(house, state):
    entity = await house.sensor()
    house.report(state)
    entity._handle_tick(house.clock.astimezone(UTC))
    assert entity.native_value is None


async def test_a_meter_that_is_not_energy_is_not_read(house, caplog):
    house.unit = "kW"
    entity = await house.sensor()
    house.run(entity)
    assert entity.native_value is None
    assert caplog.text.count("is not an energy meter") == 1


async def test_amber_flag_for_the_current_interval_is_used(house):
    house.entry.options[CONF_DEMAND_WINDOW_START] = "01:00:00"
    house.entry.options[CONF_DEMAND_WINDOW_END] = "02:00:00"
    house.coordinator.data.general_forecast = [
        {
            "start_time": house.clock.replace(hour=17).isoformat(),
            "end_time": house.clock.replace(hour=17, minute=30).isoformat(),
            "duration": 30,
            "demand_window": True,
        }
    ]
    entity = await house.sensor()
    house.run(entity)
    assert entity.extra_state_attributes["half_hour_start"].startswith(
        "2026-06-10T17:00"
    )


async def test_the_peak_survives_a_reload(house):
    entity = await house.sensor()
    house.run(entity)
    await entity.async_will_remove_from_hass()

    again = await house.sensor()
    assert again.native_value == pytest.approx(3.0, abs=0.1)


async def test_changing_the_meter_starts_again(house):
    entity = await house.sensor()
    house.run(entity)
    house.entry.options[CONF_GRID_IMPORT_METER] = "sensor.another_meter"
    entity._handle_tick(house.clock.astimezone(UTC))
    assert entity.native_value is None


async def test_state_is_written_only_when_something_changes(house):
    entity = await house.sensor()
    house.run(entity)
    writes = entity.async_write_ha_state.call_count
    assert writes < 25  # not once a minute for three hours
    house.run(entity, "19:04")
    assert entity.async_write_ha_state.call_count == writes


async def test_a_failure_is_contained_and_logged_once(house, caplog):
    entity = await house.sensor()
    house.hass.states.get = MagicMock(side_effect=RuntimeError("boom"))
    house.run(entity, "16:05")
    assert caplog.text.count("Demand peak could not be updated") == 1


async def test_a_broken_store_does_not_stop_the_sensor(house):
    with patch.object(FakeStore, "async_load", side_effect=RuntimeError("bad file")):
        entity = await house.sensor()
    house.run(entity)
    assert entity.native_value == pytest.approx(3.0, abs=0.1)


async def test_it_takes_no_part_in_the_coordinator_tick(house):
    """It runs on its own timer, so no failure in it can reach the tick."""
    coordinator = LocalShiftCoordinator(house.hass, house.entry)
    house.coordinator = coordinator
    before = dict(vars(coordinator.data))
    house.state = SimpleNamespace(state="1", last_reported=None, attributes=None)
    entity = await house.sensor()
    entity._handle_tick(house.clock.astimezone(UTC))

    assert coordinator._update_callbacks == []
    assert dict(vars(coordinator.data)) == before
    coordinator.notify_listeners()  # the tick's fan-out still runs
