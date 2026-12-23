"""An unreadable entity is unknown, not zero and not its last value.

#1312 (power sensors), #1308 (backup reserve), #1310 (weather).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.localshift.computation_engine import ComputationEngine
from custom_components.localshift.const import (
    CONF_WEATHER_ENTITY,
    DEFAULT_ENTITY_IDS,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.coordinator.tick_scheduler import TickScheduler
from custom_components.localshift.forecast.solar_events import SolarEventDetector
from custom_components.localshift.state.reader import StateReader
from custom_components.localshift.utils.costs import CostTracker

AEDT = timezone(timedelta(hours=11))
NOW = datetime(2026, 12, 12, 12, 10, tzinfo=AEDT)
POWER = ("grid_power", "battery_power", "solar_power", "load_power")
FLAGGED = ("solar_power", "load_power")


def _reader(states: dict[str, str], options: dict | None = None) -> StateReader:
    def get(entity_id):
        if entity_id not in states:
            return None
        return SimpleNamespace(
            state=states[entity_id],
            attributes={"temperature": 25.4},
            last_updated=NOW,
            last_reported=NOW,
        )

    entry = MagicMock()
    entry.data = {}
    entry.options = options or {}
    hass = MagicMock()
    hass.states.get = get
    hass.states.async_all.return_value = []
    return StateReader(hass, entry, MagicMock())


def _read(states: dict[str, str]) -> tuple[StateReader, CoordinatorData]:
    reader = _reader(states)
    data = CoordinatorData()
    reader.read_all_external_state(data)
    return reader, data


@pytest.mark.parametrize("name", POWER)
@pytest.mark.parametrize("state", ["unavailable", "unknown", "junk", None])
def test_an_unreadable_power_sensor_reads_as_the_placeholder(name, state):
    entity = DEFAULT_ENTITY_IDS[f"teslemetry_{name}"]
    _, data = _read({} if state is None else {entity: state})

    assert getattr(data, f"{name}_kw") == 0.0
    if name in FLAGGED:
        assert getattr(data, f"{name}_available") is False


@pytest.mark.parametrize("name", FLAGGED)
def test_a_real_zero_is_still_a_reading(name):
    _, data = _read({DEFAULT_ENTITY_IDS[f"teslemetry_{name}"]: "0"})

    assert getattr(data, f"{name}_available") is True


def _daylight_data(solar_state: str) -> CoordinatorData:
    _, data = _read({DEFAULT_ENTITY_IDS["teslemetry_solar_power"]: solar_state})
    start = NOW.replace(minute=0)
    data.solcast_today = [{"period_start": start.isoformat(), "pv_estimate": 4.0}]
    data.optimizer_last_apply_status = "ready_to_apply"
    data.optimizer_apply_plan = {"mode": "self_consumption"}
    return data


def test_an_unreadable_solar_sensor_is_not_a_cloud_event():
    data = _daylight_data("unavailable")

    assert SolarEventDetector().evaluate(data, NOW) is False
    assert data.cloud_event_solar_scale_factor is None
    assert data.cloud_event_diagnostics["status"] == "no_reading"


def test_an_outage_neither_clears_a_cloud_event_nor_counts_towards_clearing():
    detector = SolarEventDetector()
    assert detector.evaluate(_daylight_data("0.1"), NOW) is True
    recovering = _daylight_data("3.5")
    detector.evaluate(recovering, NOW + timedelta(minutes=1))

    gone = _daylight_data("unavailable")
    gone.cloud_event_solar_scale_factor = 0.1
    detector.evaluate(gone, NOW + timedelta(minutes=2))
    assert gone.cloud_event_solar_scale_factor == 0.1

    # 14 minutes after recovery began, but the clearing timer restarts here.
    assert detector.evaluate(recovering, NOW + timedelta(minutes=15)) is False


def _run_backfill(readable_at) -> list[tuple[str, float]]:
    recorded: list[tuple[str, float]] = []
    tracker = SimpleNamespace(
        backfill_actual=lambda start, kwh, is_boost=None: recorded.append((
            start.strftime("%H:%M"),
            round(kwh, 3),
        )),
        evict_stale_pendings=lambda: None,
    )
    data = CoordinatorData()
    scheduler = TickScheduler(
        SimpleNamespace(data=data, solar_accuracy_tracker=tracker)
    )
    start = NOW.replace(minute=0)
    with patch("homeassistant.util.dt.now") as now:
        for i in range(8):  # 12:00 .. 12:35
            now.return_value = start + timedelta(minutes=5 * i)
            data.solar_power_available = readable_at(5 * i)
            data.solar_power_kw = 2.0 if data.solar_power_available else 0.0
            scheduler._backfill_solar_actual()
    return recorded


def test_a_solar_outage_is_not_recorded_as_zero_generation():
    assert _run_backfill(lambda minute: False) == []


def test_an_outage_does_not_count_as_covered_time():
    """15 of 30 minutes read: under the 70% coverage gate, so discarded."""
    assert _run_backfill(lambda minute: not 5 <= minute <= 15) == []


def test_a_fully_read_period_is_still_recorded():
    assert _run_backfill(lambda minute: True) == [("12:00", 1.0)]


def test_unreadable_soc_is_not_a_baseline_for_cost_accrual():
    tracker = CostTracker(MagicMock())
    data = CoordinatorData(grid_power_kw=3.0, battery_power_kw=-3.0, soc=55.0)
    tracker._accumulate_energy_kwh(data)

    data.soc, data.soc_available = 0.0, False
    data.grid_power_kw = -2.0
    tracker._accumulate_energy_kwh(data)
    assert data.export_while_battery_not_full_kwh_today == 0.0

    data.soc, data.soc_available = 55.0, True
    data.grid_power_kw = 3.0
    tracker._accumulate_energy_kwh(data)
    assert data.soc_gain_during_grid_charge_kwh_today == 0.0


def _ready_states(reserve: str) -> dict[str, str]:
    return {
        DEFAULT_ENTITY_IDS["teslemetry_soc"]: "55",
        DEFAULT_ENTITY_IDS["teslemetry_operation_mode"]: "autonomous",
        DEFAULT_ENTITY_IDS["teslemetry_backup_reserve"]: reserve,
        DEFAULT_ENTITY_IDS["pricing_general_price"]: "0.20",
        DEFAULT_ENTITY_IDS["pricing_feed_in_price"]: "0.05",
    }


@pytest.mark.parametrize("reserve", ["unavailable", "unknown", "junk"])
def test_an_unreadable_reserve_fails_readiness_and_claims_no_mode(reserve):
    reader, data = _read(_ready_states(reserve))
    data.forecast_ready = True
    reader.check_automation_ready(data, suppress_warning=True)
    ComputationEngine._detect_hardware_modes(MagicMock(), data)

    assert data.backup_reserve is None
    assert data.automation_ready_status["backup_reserve"] is False
    assert data.force_discharge_active is False
    assert data.boost_charge_active is False
    assert data.force_charge_active is False


def test_a_real_zero_reserve_is_still_force_discharge():
    _, data = _read(_ready_states("0"))
    ComputationEngine._detect_hardware_modes(MagicMock(), data)

    assert data.force_discharge_active is True


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
def test_an_unreadable_weather_entity_clears_the_last_reading(state):
    states = {"weather.home": "sunny"}
    reader = _reader(states, {CONF_WEATHER_ENTITY: "weather.home"})
    data = CoordinatorData()
    reader._read_weather_state(data)
    assert data.weather_temperature_current == 25.4

    if state is None:
        states.clear()
    else:
        states["weather.home"] = state
    reader._read_weather_state(data)

    assert data.weather_temperature_current == 0.0
    assert data.weather_condition == "unknown"
