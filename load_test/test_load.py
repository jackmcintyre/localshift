"""Load, run, reload and unload the whole integration on a current Home Assistant.

The version is pinned in requirements.txt. Every state below is invented. Dry
run is on and the test Home Assistant has no devices, so nothing can reach a
battery.
"""

import logging
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    mock_integration,
)

from custom_components.localshift import const
from custom_components.localshift.switch import SWITCH_STATE_PREFIX

# The clock is frozen here, and every forecast is built around it.
NOW = "2030-01-15T12:00:00+10:00"


@pytest.fixture(autouse=True)
def _home_assistant(recorder_mock, enable_custom_integrations):
    """The recorder has to be set up before anything else asks for hass."""


def _price(start):
    return 0.10 if 10 <= start.hour < 14 else 0.50 if 17 <= start.hour < 21 else 0.30


def _price_slots(now, scale):
    """A day of half-hour price forecast starting at the current half hour."""
    first = now.replace(minute=now.minute // 30 * 30)
    starts = (first + timedelta(minutes=30 * i) for i in range(48))
    return [
        {
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=30)).isoformat(),
            "duration": 30,
            "per_kwh": round(_price(start) * scale, 2),
            "spike_status": "none",
        }
        for start in starts
    ]


def _solar(midnight):
    """One Solcast day: flat generation from 08:00 to 16:00."""
    starts = (midnight + timedelta(minutes=30 * i) for i in range(48))
    return {
        "detailedForecast": [
            {
                "period_start": start.isoformat(),
                "pv_estimate": kw,
                "pv_estimate10": kw / 2,
                "pv_estimate90": kw,
            }
            for start in starts
            for kw in [2.0 if 8 <= start.hour < 16 else 0.0]
        ],
        "analysis": {
            "estimate10_kwh": 10.0,
            "estimate90_kwh": 20.0,
            "spread_kwh": 10.0,
            "confidence": 0.5,
            "intervals": [],
        },
    }


def _set_house(hass, now):
    """Battery, meter and solar states, under the integration's default ids."""
    kw = {"unit_of_measurement": "kW"}
    midnight = now.replace(hour=0, minute=0)
    house = {
        const.CONF_TESLEMETRY_OPERATION_MODE: ("self_consumption", {}),
        const.CONF_TESLEMETRY_BACKUP_RESERVE: (20, {}),
        const.CONF_TESLEMETRY_SOC: (50, {"unit_of_measurement": "%"}),
        const.CONF_TESLEMETRY_GRID_POWER: (0.0, kw),
        const.CONF_TESLEMETRY_BATTERY_POWER: (-1.0, kw),
        const.CONF_TESLEMETRY_SOLAR_POWER: (2.0, kw),
        const.CONF_TESLEMETRY_LOAD_POWER: (1.0, kw),
        const.CONF_TESLEMETRY_ALLOW_EXPORT: ("pv_only", {}),
        const.CONF_TESLEMETRY_ALLOW_CHARGING_FROM_GRID: ("off", {}),
        const.CONF_TESLEMETRY_GRID_SERVICES: ("off", {}),
        const.CONF_TESLEMETRY_STORM_WATCH: ("off", {}),
        const.CONF_TESLEMETRY_SELL_TARIFF: ("off", {}),
        const.CONF_SOLCAST_FORECAST_TODAY: (16, _solar(midnight)),
        const.CONF_SOLCAST_FORECAST_TOMORROW: (16, _solar(midnight + timedelta(1))),
        const.CONF_SOLCAST_ACCURACY: (10, {}),
    }
    for key, (state, attributes) in house.items():
        hass.states.async_set(const.DEFAULT_ENTITY_IDS[key], state, attributes)


def _price_ids(source):
    """The entry data that names one pricing source's entities."""
    express = source == const.PRICING_SOURCE_AMBER_EXPRESS
    name = "amber_express_example" if express else "example"
    data = {
        const.CONF_PRICING_DATA_SOURCE: source,
        const.CONF_PRICING_GENERAL_PRICE: f"sensor.{name}_general_price",
        const.CONF_PRICING_FEED_IN_PRICE: f"sensor.{name}_feed_in_price",
        const.CONF_PRICING_PRICE_SPIKE: f"binary_sensor.{name}_price_spike",
    }
    if not express:
        data[const.CONF_PRICING_GENERAL_FORECAST] = f"sensor.{name}_general_forecast"
        data[const.CONF_PRICING_FEED_IN_FORECAST] = f"sensor.{name}_feed_in_forecast"
    return data


def _set_prices(hass, data, now):
    """Price states for the entities in `data`, in their source's shape."""
    hass.states.async_set(data[const.CONF_PRICING_PRICE_SPIKE], "off")
    for price_key, forecast_key, scale in (
        (const.CONF_PRICING_GENERAL_PRICE, const.CONF_PRICING_GENERAL_FORECAST, 1),
        (const.CONF_PRICING_FEED_IN_PRICE, const.CONF_PRICING_FEED_IN_FORECAST, 0.2),
    ):
        slots = _price_slots(now, scale)
        attributes = {"unit_of_measurement": "$/kWh"}
        if forecast_key in data:  # Amber: the forecast is its own entity.
            hass.states.async_set(
                data[forecast_key], slots[0]["per_kwh"], {"forecasts": slots}
            )
        else:
            attributes["detailedForecast"] = slots
        hass.states.async_set(data[price_key], slots[0]["per_kwh"], attributes)


def _set_weather(hass, now):
    hass.states.async_set("weather.example", "sunny", {"temperature": 20.0})

    async def get_forecasts(call):
        hours = [now + timedelta(hours=i) for i in range(48)]
        forecast = [{"datetime": h.isoformat(), "temperature": 20.0} for h in hours]
        return {"weather.example": {"forecast": forecast}}

    hass.services.async_register(
        "weather",
        "get_forecasts",
        get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )


def _set_sources(hass, prices):
    """Every state and service the integration reads."""
    now = dt_util.now()
    _set_house(hass, now)
    _set_prices(hass, prices, now)
    _set_weather(hass, now)


def _assert_running(hass, entry):
    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {e.domain for e in entities} == set(const.PLATFORMS)
    unavailable = [
        e.entity_id
        for e in entities
        if not e.disabled
        and ((s := hass.states.get(e.entity_id)) is None or s.state == "unavailable")
    ]
    assert not unavailable
    assert hass.states.get("switch.localshift_dry_run").state == "on"
    assert hass.states.get("sensor.localshift_optimizer_summary").state == "success"
    # The plan was made from the forecasts above, not from nothing.
    plan = hass.states.get("sensor.localshift_optimizer_plan_detailed")
    decisions = plan.attributes["decisions"]
    assert {0.1, 0.3, 0.5} <= {d["buy_price"] for d in decisions}
    assert {0.02, 0.06, 0.1} <= {d["sell_price"] for d in decisions}
    assert any(d["solar_kwh"] > 0 for d in decisions)
    # Still planning, not only at start-up. A plan is made on each 1-minute tick.
    computed = dt_util.parse_datetime(plan.attributes["computed_at"])
    assert dt_util.now() - computed < timedelta(minutes=2)


async def _run(hass, freezer, minutes):
    for _ in range(minutes):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.freeze_time(NOW)
@pytest.mark.parametrize(
    "source", [const.PRICING_SOURCE_AMBER, const.PRICING_SOURCE_AMBER_EXPRESS]
)
@pytest.mark.parametrize(
    "states_first", [True, False], ids=["first_install", "restart"]
)
async def test_loads_reloads_and_unloads(hass, freezer, caplog, source, states_first):
    await hass.config.async_set_time_zone("Australia/Brisbane")
    # The manifest depends on solcast_solar, which is not part of Home Assistant.
    mock_integration(hass, MockModule("solcast_solar"))
    prices = _price_ids(source)
    entry = MockConfigEntry(
        domain=const.DOMAIN,
        data=prices | {const.CONF_WEATHER_ENTITY: "weather.example"},
        options={f"{SWITCH_STATE_PREFIX}{const.SWITCH_DRY_RUN}": True},
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)

    # On a first install the sources already have states at setup. After a
    # restart none has yet, and there is no block_till_done until they do: the
    # Solcast retry sleeps on the frozen clock.
    if states_first:
        _set_sources(hass, prices)
    assert await hass.config_entries.async_setup(entry.entry_id)
    if not states_first:
        _set_sources(hass, prices)
    # Past the startup grace, and over the 1, 5 and 30 minute periodic tasks.
    await _run(hass, freezer, 31)
    _assert_running(hass, entry)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await _run(hass, freezer, 2)
    _assert_running(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED

    # Any logger: Home Assistant reports a failed platform or unload under its own.
    # Tracebacks at any level: a caught planner crash only warns, summary unchanged.
    errors = [
        f"{r.name}: {r.getMessage()}"
        for r in caplog.get_records("setup") + caplog.get_records("call")
        if r.levelno >= logging.ERROR or r.exc_info
    ]
    assert not errors
