"""The demand peak sensor's wiring (issue #1419), on a real Home Assistant core.

All numbers are made up. The state machine, entity platform, Store and interval
timer are Home Assistant's own; only the clock is set by the test.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import event
from homeassistant.helpers.entity_platform import EntityPlatform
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
STORE = ".storage/localshift.demand_peak.entry"


class House:
    """A home importing 3 kW from 16:50 to 17:40.

    Its meter reports every five minutes and runs 150 seconds behind.
    """

    def __init__(self, hass):
        self.hass = hass
        self.clock = datetime(
            2026, 6, 10, 16, 0, tzinfo=dt_util.get_default_time_zone()
        )
        self.unit = "kWh"
        self.entry = MagicMock()
        self.entry.entry_id = "entry"
        self.entry.options = {
            CONF_GRID_IMPORT_METER: METER,
            CONF_DEMAND_WINDOW_START: "15:00:00",
            CONF_DEMAND_WINDOW_END: "21:00:00",
        }
        self.coordinator = MagicMock()
        self.coordinator.data = SimpleNamespace(general_forecast=[])
        self.platform = None

    def now(self):
        return self.clock.astimezone(UTC)

    def kwh(self, now):
        start = now.replace(hour=16, minute=50, second=0)
        end = now.replace(hour=17, minute=40, second=0)
        return 3 * max((min(now, end) - start).total_seconds(), 0) / 3600

    def report(self, value=None, **attributes):
        """Write the meter into the state machine, as the house clock has it."""
        if value is None:
            scale = {"Wh": 1000, "MWh": 0.001}.get(self.unit, 1)
            value = str(self.kwh(self.clock - timedelta(seconds=150)) * scale)
        self.hass.states.async_set_internal(
            METER,
            value,
            {"unit_of_measurement": self.unit, **attributes},
            False,
            None,
            None,
            self.clock.timestamp(),
        )

    async def sensor(self):
        self.platform = EntityPlatform(
            hass=self.hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name="localshift",
            platform=None,
            scan_interval=timedelta(seconds=30),
            entity_namespace=None,
        )
        self.platform.config_entry = None
        entity = DemandPeakSensor(self.coordinator, self.entry)
        await self.platform.async_add_entities([entity])
        await self.hass.async_block_till_done()
        return entity

    async def unload(self):
        await self.platform.async_reset()
        await self.hass.async_block_till_done()

    def state(self, entity):
        return self.hass.states.get(entity.entity_id)

    def run(self, entity, until="19:00"):
        hour, minute = map(int, until.split(":"))
        end = self.clock.replace(hour=hour, minute=minute)
        while self.clock < end:
            self.clock += timedelta(minutes=1)
            if self.clock.minute % 5 == 0:
                self.report()
            entity._handle_tick(self.now())


@pytest.fixture
async def house(tmp_path):
    zone = dt_util.get_default_time_zone()
    hass = HomeAssistant(str(tmp_path))
    await hass.config.async_set_time_zone("Australia/Sydney")
    await dr.async_load(hass)
    await er.async_load(hass)
    house = House(hass)
    with (
        patch.object(dt_util, "utcnow", house.now),
        patch.object(event, "time_tracker_utcnow", house.now),
    ):
        yield house
        await hass.async_stop(force=True)
    dt_util.set_default_time_zone(zone)


async def test_shows_the_peak_half_hour_and_no_cost_without_a_rate(house):
    house.report()
    entity = await house.sensor()
    house.run(entity)

    state = house.state(entity)
    assert float(state.state) == pytest.approx(3.0, abs=0.1)
    assert state.attributes["unit_of_measurement"] == "kW"
    assert state.attributes["half_hour_start"].startswith("2026-06-10T17:00:00")
    assert state.attributes["billing_period_start"] == "2026-06-01"
    assert state.attributes["incomplete_half_hours"] == 0
    # first seen on 10 June, so earlier half-hours of the period were missed
    assert state.attributes["peak_is_lower_bound"] is True
    assert state.attributes["meter_entity"] == METER
    assert "estimated_cost" not in state.attributes


@pytest.mark.parametrize(("reset_day", "days"), [(1, 30), (15, 31)])
async def test_cost_is_rate_times_peak_times_days_in_the_period(house, reset_day, days):
    house.entry.options[CONF_DEMAND_RATE] = 20.0
    house.entry.options[CONF_BILLING_RESET_DAY] = float(reset_day)
    entity = await house.sensor()
    house.run(entity)

    state = house.state(entity)
    assert state.attributes["estimated_cost"] == pytest.approx(
        float(state.state) * 20 * days / 100, abs=0.05
    )


@pytest.mark.parametrize("unit", ["Wh", "MWh"])
async def test_other_energy_units(house, unit):
    house.unit = unit
    entity = await house.sensor()
    house.run(entity)
    assert float(house.state(entity).state) == pytest.approx(3.0, abs=0.1)


async def test_no_meter_configured_is_unknown_and_guesses_nothing(house, tmp_path):
    del house.entry.options[CONF_GRID_IMPORT_METER]
    entity = await house.sensor()
    house.run(entity)
    await house.unload()

    assert entity.native_value is None
    assert entity.extra_state_attributes == {"meter_entity": None}
    assert not (tmp_path / STORE).exists()


@pytest.mark.parametrize("value", ["unavailable", "unknown", "nan", "soon"])
async def test_an_unreadable_meter_gives_no_number(house, value):
    house.report(value)
    entity = await house.sensor()
    assert house.state(entity).state == "unknown"


async def test_a_meter_that_is_not_energy_is_not_read(house, caplog):
    house.unit = "kW"
    entity = await house.sensor()
    house.run(entity)
    assert entity.native_value is None
    assert caplog.text.count("is not an energy meter") == 1


async def test_a_new_last_reset_is_never_read_as_energy(house):
    """The new count starts above the old one: only ``last_reset`` shows it."""
    entity = await house.sensor()
    for minute in range(0, 45, 5):
        value, cycle = (10.0, "a") if minute < 10 else (12.0, "b")
        house.clock = house.clock.replace(hour=16, minute=minute)
        house.report(str(value), last_reset=cycle)
        entity._handle_tick(house.now())

    assert entity.native_value is None
    assert entity.extra_state_attributes["incomplete_half_hours"] == 1


def _flagged(house, hour, minute, value):
    start = house.clock.replace(hour=hour, minute=minute)
    return {
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(minutes=30)).isoformat(),
        "duration": 30,
        "demand_window": value,
    }


async def test_amber_flag_for_the_current_interval_is_used(house):
    house.entry.options[CONF_DEMAND_WINDOW_START] = "01:00:00"
    house.entry.options[CONF_DEMAND_WINDOW_END] = "02:00:00"
    house.coordinator.data.general_forecast = [_flagged(house, 17, 0, True)]
    entity = await house.sensor()
    house.run(entity)
    assert entity.extra_state_attributes["half_hour_start"].startswith(
        "2026-06-10T17:00"
    )


async def test_an_amber_flag_of_off_overrides_the_configured_window(house):
    house.coordinator.data.general_forecast = [
        _flagged(house, hour, minute, False)
        for hour in range(16, 20)
        for minute in (0, 30)
    ]
    entity = await house.sensor()
    house.run(entity)
    assert entity.native_value is None


async def test_the_peak_survives_a_reload(house, tmp_path):
    entity = await house.sensor()
    house.run(entity)
    await house.unload()

    saved = json.loads((tmp_path / STORE).read_text())["data"]
    assert saved["meter"] == METER
    assert saved["tracker"]["peak"][0] == pytest.approx(1.5, abs=0.05)

    again = await house.sensor()
    assert float(house.state(again).state) == pytest.approx(3.0, abs=0.1)


async def test_the_record_is_saved_while_running(house, tmp_path, monkeypatch):
    """A crash skips the unload: the peak must already be on disk."""
    monkeypatch.setattr(demand, "_SAVE_DELAY", 0)
    entity = await house.sensor()
    house.run(entity)
    await asyncio.sleep(0.05)
    await house.hass.async_block_till_done()

    saved = json.loads((tmp_path / STORE).read_text())["data"]
    assert saved["tracker"]["peak"][0] == pytest.approx(1.5, abs=0.05)


async def test_a_cleared_meter_leaves_only_its_attribute_after_a_restart(
    house, tmp_path
):
    """A save still pending when the meter is cleared holds no meter."""
    entity = await house.sensor()
    house.run(entity)
    del house.entry.options[CONF_GRID_IMPORT_METER]
    entity._handle_tick(house.now())
    record = entity._record()
    assert record == {"meter": None, "tracker": None}
    await house.unload()
    (tmp_path / ".storage").mkdir(exist_ok=True)
    (tmp_path / STORE).write_text(
        json.dumps({"version": 1, "key": "k", "data": record})
    )

    again = await house.sensor()
    assert again.extra_state_attributes == {"meter_entity": None}


async def test_the_configured_window_ends_the_count(house):
    house.entry.options[CONF_DEMAND_WINDOW_END] = "17:00:00"
    house.report()
    entity = await house.sensor()
    house.run(entity)
    # the house imports on to 17:40, but only 16:30 is inside the window
    assert entity.extra_state_attributes["half_hour_start"].startswith(
        "2026-06-10T16:30"
    )


async def test_an_unavailable_meter_is_not_taken_to_have_imported_nothing(house):
    house.report()
    entity = await house.sensor()
    house.report("unavailable")
    while house.clock.hour < 17:
        house.clock += timedelta(minutes=1)
        entity._handle_tick(house.now())
    assert entity.native_value is None


async def test_another_meters_peak_is_not_restored(house):
    entity = await house.sensor()
    house.run(entity)
    await house.unload()

    house.entry.options[CONF_GRID_IMPORT_METER] = "sensor.another_meter"
    again = await house.sensor()
    assert again.native_value is None
    assert again.extra_state_attributes["meter_entity"] == "sensor.another_meter"


async def test_changing_the_meter_starts_again(house):
    entity = await house.sensor()
    house.run(entity)
    house.entry.options[CONF_GRID_IMPORT_METER] = "sensor.another_meter"
    entity._handle_tick(house.now())
    assert house.state(entity).state == "unknown"


async def test_it_ticks_on_its_own_timer_until_it_is_unloaded(house, monkeypatch):
    monkeypatch.setattr(demand, "_TICK", timedelta(milliseconds=5))
    entity = await house.sensor()

    with patch.object(entity, "_update", wraps=entity._update) as update:
        await asyncio.sleep(0.05)
        assert update.call_count > 1
        await house.unload()
        update.reset_mock()
        await asyncio.sleep(0.05)
        assert update.call_count == 0


async def test_state_is_written_only_when_something_changes(house):
    entity = await house.sensor()
    with patch.object(
        entity, "async_write_ha_state", wraps=entity.async_write_ha_state
    ) as write:
        house.run(entity)
        writes = write.call_count
        assert 0 < writes < 25  # not once a minute for three hours
        house.run(entity, "19:04")
        assert write.call_count == writes


async def test_a_failure_is_contained_and_logged_once(house, caplog):
    entity = await house.sensor()
    with patch.object(entity, "_read_meter", side_effect=RuntimeError("boom")):
        house.run(entity, "16:05")
    assert caplog.text.count("Demand peak could not be updated") == 1


@pytest.mark.parametrize(
    "stored",
    [
        "{bad json",
        '{"version": 1, "key": "k", "data": [1, 2]}',
        '{"version": 1, "key": "k", "data": {"meter": "sensor.test_grid_imported",'
        ' "tracker": {"slots": [1]}}}',
    ],
)
async def test_a_damaged_store_does_not_stop_the_sensor(house, tmp_path, stored):
    (tmp_path / ".storage").mkdir(exist_ok=True)
    (tmp_path / STORE).write_text(stored)
    entity = await house.sensor()
    house.run(entity)
    assert float(house.state(entity).state) == pytest.approx(3.0, abs=0.1)


async def test_it_takes_no_part_in_the_coordinator_tick(house):
    """It runs on its own timer, so no failure in it can reach the tick."""
    coordinator = LocalShiftCoordinator(house.hass, house.entry)
    house.coordinator = coordinator
    before = dict(vars(coordinator.data))
    house.report("1", unit_of_measurement=None)
    entity = await house.sensor()
    entity._handle_tick(house.now())

    assert coordinator._update_callbacks == []
    assert dict(vars(coordinator.data)) == before
    coordinator.notify_listeners()  # the tick's fan-out still runs
