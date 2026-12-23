"""An unreadable entity is unknown, not zero and not its last value.

#1312 (power sensors), #1308 (backup reserve), #1310 (weather).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.computation_engine import ComputationEngine
from custom_components.localshift.const import (
    CONF_WEATHER_ENTITY,
    DEFAULT_ENTITY_IDS,
    BatteryMode,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.coordinator.tick_scheduler import TickScheduler
from custom_components.localshift.engine.optimizer_facade import (
    _HOLD_OBSERVABLE_MODES,
    OptimizerFacade,
)
from custom_components.localshift.forecast.load_deviation import (
    LoadDeviationDetector,
)
from custom_components.localshift.forecast.solar_accuracy import SolarAccuracyTracker
from custom_components.localshift.forecast.solar_events import SolarEventDetector
from custom_components.localshift.services.notification_service import (
    NotificationService,
)
from custom_components.localshift.state.reader import StateReader
from custom_components.localshift.utils.costs import CostTracker
from tests.state.test_readiness_fallback import _Rig

AEDT = timezone(timedelta(hours=11))
NOW = datetime(2026, 12, 12, 12, 10, tzinfo=AEDT)
PERIOD = NOW.replace(minute=0).astimezone().strftime("%H:%M")
POWER = ("grid_power", "battery_power", "solar_power", "load_power")
FLAGGED = POWER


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
    assert _run_backfill(lambda minute: True) == [(PERIOD, 1.0)]


@pytest.mark.parametrize("bad", [0, 5, 10, 15, 20, 25, 30])
def test_one_unread_tick_still_records_the_period(bad):
    """#893: a single missing tick is bridged by the readings either side."""
    recorded = _run_backfill(lambda minute: minute != bad)

    assert [period for period, _ in recorded] == [PERIOD]
    if bad:
        assert recorded[0][1] == 1.0


def test_two_separate_unread_ticks_are_each_bridged():
    assert _run_backfill(lambda minute: minute not in (5, 15)) == [(PERIOD, 1.0)]


def test_a_completed_period_is_flushed_during_an_outage():
    assert _run_backfill(lambda minute: minute <= 25) == [(PERIOD, 0.833)]


def test_an_outage_restarts_the_onset_window():
    detector = SolarEventDetector()
    assert detector.evaluate(_daylight_data("1.5"), NOW) is False
    detector.evaluate(_daylight_data("unavailable"), NOW + timedelta(minutes=5))

    later = NOW + timedelta(minutes=11)
    assert detector.evaluate(_daylight_data("1.5"), later) is False


def test_unreadable_soc_is_not_a_baseline_for_cost_accrual():
    tracker = CostTracker(MagicMock())
    data = CoordinatorData(grid_power_kw=3.0, battery_power_kw=-3.0, soc=55.0)
    tracker._accumulate_energy_kwh(data)

    data.soc, data.soc_available = 0.0, False
    data.grid_power_kw = -2.0
    tracker._accumulate_energy_kwh(data)
    assert data.export_while_battery_not_full_kwh_today == 0.0

    data.soc, data.soc_available = 65.0, True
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
    assert data.weather_condition == "unavailable"


@pytest.mark.parametrize("name", ["battery_power", "grid_power"])
def test_the_tesla_hold_is_not_fed_an_unreadable_reading(name):
    facade = OptimizerFacade.__new__(OptimizerFacade)
    facade._tesla_hold = MagicMock(held=False)
    facade._tesla_hold.update.return_value = False
    data = CoordinatorData(battery_power_kw=0.0, grid_power_kw=-2.0, soc=50.0)
    data.mode_backstop_allowed = True
    data.active_mode = next(iter(_HOLD_OBSERVABLE_MODES))
    setattr(data, f"{name}_available", False)
    config = SimpleNamespace(demand_window_target_soc_pct=90)

    facade._tesla_hold_mode(data, config, False)

    args = facade._tesla_hold.update.call_args.args
    assert args[3 if name == "battery_power" else 4] is None


@pytest.mark.parametrize("available", [True, False])
def test_an_unreadable_load_is_not_a_load_deviation(available):
    data = CoordinatorData(load_power_available=available)
    data.optimizer_last_apply_status = "ready_to_apply"
    data.optimizer_apply_plan = {"mode": "self_consumption"}
    data.optimizer_decisions = [{"timestamp_iso": NOW.isoformat()}]
    data.load_forecast_slots = [3.5]
    detector = LoadDeviationDetector()

    fired = [detector.evaluate(data, NOW + timedelta(minutes=m)) for m in range(20)]

    assert any(fired) is available


def test_no_weather_reading_picks_no_weather_bucket():
    tracker = SolarAccuracyTracker.__new__(SolarAccuracyTracker)
    seen: list[str | None] = []

    def metric(tod, weather, season, value):
        seen.append(weather)

    tracker._compute_context_metric = metric
    tracker.get_bias_correction("morning", "unavailable", "summer")

    assert seen == [None, None]
    assert tracker._normalize_weather("unavailable") == "unavailable"


def test_the_override_notification_copes_with_no_reserve_reading():
    service = NotificationService.__new__(NotificationService)
    service._is_notification_enabled = lambda switch: True
    service._get_dry_run_prefix = lambda: ""
    service.send_notification = AsyncMock()
    data = CoordinatorData(operation_mode="self_consumption", backup_reserve=None)

    asyncio.run(
        service.send_tesla_override_notification(data, detected=True, corroborated=True)
    )

    assert "reserve=unknown" in str(service.send_notification.call_args)


def _inversion_run(ticks: list[str]) -> list[int]:
    """One health tick a minute while exporting; return the abandoning ticks.

    "bad" is charging off the grid, "ok" a healthy export, "gap" unreadable.
    """
    rig = _Rig()
    rig.machine._commanded_mode = BatteryMode.PROACTIVE_EXPORT
    abandoned = []
    for minute, tick in enumerate(ticks):
        rig.data.battery_power_available = tick != "gap"
        rig.data.battery_power_kw = {"bad": -5.0, "ok": 3.0, "gap": 0.0}[tick]
        rig.data.grid_power_kw = {"bad": 6.0, "ok": -2.0, "gap": 0.0}[tick]
        now = NOW + timedelta(minutes=minute)
        with patch("homeassistant.util.dt.now", return_value=now):
            if asyncio.run(rig.machine._abandon_inverted_export(rig.data)):
                abandoned.append(minute)
                break
    return abandoned


@pytest.mark.parametrize(
    ("ticks", "expected"),
    [
        (["bad", "gap", "bad"], [2]),
        (["gap", "bad", "gap", "bad"], [3]),
        (["bad", "gap", "gap", "bad"], [3]),
        (["bad"] + ["gap"] * 30 + ["ok", "bad"], []),
        (["gap"] * 5, []),
    ],
    ids=["one-bad-tick", "every-second", "two-in-three", "stale-timer", "all-out"],
)
def test_unreadable_power_keeps_the_export_inversion_timer(ticks, expected):
    assert _inversion_run(ticks) == expected
