"""A price feed that stops updating counts as unavailable (#1405)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.localshift.const import (
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_PRICE,
    BatteryMode,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.state.price_freshness import (
    PRICE_STALE_AFTER,
    PriceFreshness,
)
from custom_components.localshift.state.reader import StateReader
from tests.state.test_readiness_fallback import _Rig

START = datetime(2026, 6, 10, 2, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def clock():
    now = [START]
    with patch("homeassistant.util.dt.now", side_effect=lambda: now[0]):
        yield now


def _state(end, estimate=False, value="0.10", start=None):
    attributes = {} if estimate is None else {"estimate": estimate}
    if start is not None:
        attributes["start_time"] = start.isoformat()
    if end is not None:
        attributes["end_time"] = end.isoformat() if isinstance(end, datetime) else end
    return MagicMock(state=value, attributes=attributes)


def _boundary(now):
    """End of the 5-minute interval covering ``now``."""
    return now - timedelta(minutes=now.minute % 5, seconds=now.second) + 5 * MINUTE


def _read(freshness, state, entity="sensor.general"):
    since = freshness.stale_since("general price", entity, state)
    freshness.log_changes()
    return since


def test_the_limit_is_fifteen_minutes(clock):
    freshness = PriceFreshness()
    end = START + 5 * MINUTE
    assert _read(freshness, _state(end)) is None

    clock[0] = end + timedelta(minutes=15)
    assert _read(freshness, _state(end)) is None

    clock[0] += timedelta(seconds=1)
    assert _read(freshness, _state(end)) == end
    assert PRICE_STALE_AFTER == timedelta(minutes=15)


def test_an_identical_price_all_night_never_trips(clock):
    freshness = PriceFreshness()
    for _ in range(8 * 60):
        end = _boundary(clock[0])
        # Each interval opens as an estimate and is confirmed a little later.
        estimate = clock[0].minute % 5 == 0
        assert _read(freshness, _state(end, estimate)) is None
        clock[0] += MINUTE


def test_the_held_price_push_does_not_count_as_confirmed(clock):
    """Amber Express shows old + one interval, as an estimate, then reverts."""
    freshness = PriceFreshness()
    old_end = START + 5 * MINUTE
    _read(freshness, _state(old_end))
    stale_at = []
    for minute in range(1, 41):
        clock[0] = START + minute * MINUTE
        held = minute % 5 in (0, 4)
        state = _state(old_end + 5 * MINUTE, True) if held else _state(old_end)
        if _read(freshness, state) is not None:
            stale_at.append(minute)

    assert stale_at == list(range(21, 41))


def test_estimates_alone_trip_after_the_limit(clock):
    freshness = PriceFreshness()
    _read(freshness, _state(START + 5 * MINUTE))
    clock[0] = START + 21 * MINUTE

    assert _read(freshness, _state(_boundary(clock[0]), True)) is not None


@pytest.mark.parametrize(
    "end",
    [None, "not a time", "2026-06-10T02:05:00", 42],
    ids=["missing", "unparseable", "naive", "not a string"],
)
def test_no_usable_end_time_means_no_check(clock, end):
    freshness = PriceFreshness()
    _read(freshness, _state(START + 5 * MINUTE))
    clock[0] = START + timedelta(hours=2)

    assert _read(freshness, _state(end)) is None
    assert _read(freshness, _state(end)) is None


def test_a_datetime_attribute_is_accepted(clock):
    state = MagicMock(state="0.1", attributes={"end_time": START - 20 * MINUTE})

    assert _read(PriceFreshness(), state) == START - 20 * MINUTE


@pytest.mark.parametrize("seen_good", [True, False])
def test_a_far_future_end_does_not_switch_the_check_off(clock, seen_good):
    freshness = PriceFreshness()
    wild = _state(START + timedelta(days=400))
    if seen_good:
        _read(freshness, _state(START))
    assert _read(freshness, wild) is None

    clock[0] = START + 16 * MINUTE

    assert _read(freshness, wild) is not None
    assert _read(freshness, _state(clock[0] + 5 * MINUTE)) is None


def test_a_thirty_minute_interval_shown_early_is_believed(clock):
    freshness = PriceFreshness()
    end = START + 60 * MINUTE
    _read(freshness, _state(end))
    clock[0] = end + 15 * MINUTE

    assert _read(freshness, _state(end)) is None


@pytest.mark.parametrize(
    "start",
    [
        datetime(2026, 4, 4, 15, 30, tzinfo=UTC),
        datetime(2026, 10, 3, 15, 30, tzinfo=UTC),
    ],
    ids=["clocks back", "clocks forward"],
)
def test_the_clock_change_does_not_matter(clock, start):
    zone = ZoneInfo("Australia/Sydney")
    freshness = PriceFreshness()
    clock[0] = start
    frozen = None
    for minute in range(90):
        clock[0] = (start + minute * MINUTE).astimezone(zone)
        end = _boundary(start + minute * MINUTE).astimezone(zone)
        assert _read(freshness, _state(end)) is None
        frozen = end
    clock[0] = (frozen.astimezone(UTC) + 16 * MINUTE).astimezone(zone)

    assert _read(freshness, _state(frozen)) is not None


def test_a_new_entity_starts_clean(clock):
    freshness = PriceFreshness()
    _read(freshness, _state(START))
    clock[0] = START + timedelta(hours=1)
    assert _read(freshness, _state(START)) is not None

    fresh = _state(clock[0] + 5 * MINUTE, True)

    assert _read(freshness, fresh, "sensor.other") is None


def test_one_warning_per_outage_and_one_line_on_recovery(clock, caplog):
    freshness = PriceFreshness()
    with caplog.at_level(logging.INFO):
        for _ in range(2):
            end = _boundary(clock[0])
            _read(freshness, _state(end))
            clock[0] = end + 16 * MINUTE
            for _ in range(5):
                _read(freshness, _state(end))
                clock[0] += MINUTE
            for _ in range(5):
                _read(freshness, _state(_boundary(clock[0])))
                clock[0] += MINUTE

    messages = [r.getMessage() for r in caplog.records]
    assert sum("Price feed stale" in m for m in messages) == 2
    assert sum("Price feed recovered" in m for m in messages) == 2


def _reader(states):
    entry = MagicMock(
        data={
            CONF_PRICING_GENERAL_PRICE: "sensor.general",
            CONF_PRICING_FEED_IN_PRICE: "sensor.feed_in",
        },
        options={},
    )
    hass = MagicMock()
    hass.states.get.side_effect = states.get
    return StateReader(hass, entry, MagicMock())


@pytest.mark.parametrize("stuck", ["sensor.general", "sensor.feed_in"])
def test_either_stale_price_fails_readiness_and_says_which(clock, stuck):
    states = {
        e: _state(START + 5 * MINUTE) for e in ("sensor.general", "sensor.feed_in")
    }
    reader = _reader(states)
    data = CoordinatorData()
    reader.read_all_external_state(data)
    assert data.prices_available is True

    clock[0] = START + 21 * MINUTE
    for entity in states:
        if entity != stuck:
            states[entity] = _state(_boundary(clock[0]))
    reader.read_all_external_state(data)
    _, status, missing = reader.check_automation_ready(data)

    assert data.prices_available is False
    assert status["prices_available"] is False
    name = "general price" if stuck == "sensor.general" else "feed-in price"
    assert any(m.startswith(f"Price feed stale: {name} since ") for m in missing)
    assert data.general_price == 0.10


def test_an_unavailable_price_is_not_also_called_stale(clock):
    states = {
        "sensor.general": MagicMock(state="unavailable", attributes={}),
        "sensor.feed_in": _state(START + 5 * MINUTE),
    }
    reader = _reader(states)
    data = CoordinatorData()
    reader.read_all_external_state(data)

    assert data.price_stale_reason is None
    assert "Price entities unavailable" in reader.check_automation_ready(data)[2]


def test_a_reload_starts_clean(clock):
    states = {e: _state(START) for e in ("sensor.general", "sensor.feed_in")}
    _reader(states).read_all_external_state(CoordinatorData())
    clock[0] = START + timedelta(hours=1)
    for entity in states:
        states[entity] = _state(clock[0] + 5 * MINUTE, True)
    data = CoordinatorData()
    _reader(states).read_all_external_state(data)

    assert data.price_stale_reason is None


@pytest.mark.parametrize("frozen", [True, False])
def test_ninety_minutes_on_a_frozen_price_ends_the_charge(clock, frozen):
    """No events: only the regular evaluation reads the price."""
    states = {
        e: _state(START + 5 * MINUTE) for e in ("sensor.general", "sensor.feed_in")
    }
    reader = _reader(states)
    rig = _Rig()
    rig.machine._commanded_mode = BatteryMode.GRID_CHARGING
    rig.engine.plan_mode = BatteryMode.GRID_CHARGING
    rig.now = START
    stopped = None
    for minute in range(90):
        now = clock[0] = START + minute * MINUTE
        if not frozen:
            for entity in states:
                states[entity] = _state(_boundary(now))

        def read(now_data=rig.data):
            reader.read_all_external_state(now_data)
            now_data.soc, now_data.soc_available = 50.0, True
            now_data.operation_mode, now_data.backup_reserve = "backup", 80
            now_data.forecast_ready, now_data.forecast_status = True, "ready"

        rig.now = now
        with patch(
            "custom_components.localshift.state.machine.dt_util.now", return_value=now
        ):
            asyncio.run(
                rig.machine.evaluate_state_machine(
                    rig.data,
                    rig.engine,
                    read_state_func=read,
                    check_automation_ready_func=reader.check_automation_ready,
                )
            )
        if stopped is None and rig.controller.set_self_consumption.await_count:
            stopped = minute

    # Confirmed to minute 5, stale after 20, then the gate's two-minute hold.
    assert stopped == (23 if frozen else None)


def _half_hour(now, lock):
    """A 30-minute feed: an estimate until minute ``lock`` of its interval."""
    start = now - timedelta(minutes=now.minute % 30, seconds=now.second)
    return _state(start + 30 * MINUTE, now - start < lock * MINUTE, start=start)


def _stale_minutes(clock, feed, minutes, freshness=None):
    freshness = freshness or PriceFreshness()
    stale = []
    for minute in range(minutes):
        clock[0] = now = START + minute * MINUTE
        if _read(freshness, feed(now)) is not None:
            stale.append(minute)
    return stale


@pytest.mark.parametrize("lock", [1, 25, 29, 31], ids=["early", "25", "29", "never"])
def test_a_healthy_thirty_minute_feed_never_trips(clock, lock):
    assert _stale_minutes(clock, lambda now: _half_hour(now, lock), 240) == []


@pytest.mark.parametrize("lock", [25, 31], ids=["locking", "never"])
def test_a_stuck_thirty_minute_feed_trips_after_forty_minutes(clock, lock):
    frozen_at = START + 56 * MINUTE

    def feed(now):
        return _half_hour(min(now, frozen_at), lock)

    # The newest accepted interval ends at minute 60.
    assert _stale_minutes(clock, feed, 180)[0] == 101


def test_a_five_minute_feed_keeps_fifteen_minutes(clock):
    end = START + 5 * MINUTE

    def feed(now):
        return _state(
            min(_boundary(now), end), start=min(_boundary(now), end) - 5 * MINUTE
        )

    assert _stale_minutes(clock, feed, 60)[0] == 21


@pytest.mark.parametrize("start", [None, "after the end", "hours before"])
def test_an_unmeasurable_interval_keeps_the_longer_length_seen(clock, start):
    freshness = PriceFreshness()
    end = START + 30 * MINUTE
    _read(freshness, _state(end, start=START))
    later = end + 5 * MINUTE
    begin = {None: None, "after the end": later, "hours before": later - 600 * MINUTE}
    _read(freshness, _state(later, start=begin[start]))

    clock[0] = later + 40 * MINUTE
    assert _read(freshness, _state(later)) is None
    clock[0] += MINUTE
    assert _read(freshness, _state(later)) == later


def test_after_a_restart_a_held_price_delays_a_stuck_feed_by_one_interval(clock):
    """A held push shows the next interval once, estimated, then reverts."""
    freshness = PriceFreshness()
    end = START + 5 * MINUTE
    _read(freshness, _state(end, estimate=True))
    clock[0] = end
    _read(freshness, _state(end + 5 * MINUTE, estimate=True))

    clock[0] = end + 5 * MINUTE + PRICE_STALE_AFTER
    assert _read(freshness, _state(end, estimate=True)) is None
    clock[0] += MINUTE
    assert _read(freshness, _state(end, estimate=True)) == end + 5 * MINUTE


def test_once_confirmed_estimates_no_longer_count(clock):
    freshness = PriceFreshness()
    end = START + 5 * MINUTE
    _read(freshness, _state(end))
    clock[0] = end + 16 * MINUTE

    assert _read(freshness, _state(_boundary(clock[0]), estimate=True)) == end


def test_a_reading_without_an_estimate_flag_is_confirmed(clock):
    freshness = PriceFreshness()
    _read(freshness, _state(START + 5 * MINUTE))
    clock[0] = START + 30 * MINUTE

    assert _read(freshness, _state(_boundary(clock[0]), estimate=None)) is None


def test_an_older_end_does_not_take_the_newest_back(clock):
    freshness = PriceFreshness()
    newest = START + 10 * MINUTE
    _read(freshness, _state(newest))
    _read(freshness, _state(START + 5 * MINUTE))
    clock[0] = newest + 15 * MINUTE

    assert _read(freshness, _state(START + 5 * MINUTE)) is None


def test_an_unavailable_reading_keeps_the_memory_and_recovery_clears_the_reason(clock):
    states = {
        e: _state(START + 5 * MINUTE) for e in ("sensor.general", "sensor.feed_in")
    }
    reader = _reader(states)
    data = CoordinatorData()
    reader.read_all_external_state(data)
    good = dict(states)
    for entity in states:
        states[entity] = MagicMock(state="unavailable", attributes={})
    reader.read_all_external_state(data)

    clock[0] = START + 30 * MINUTE
    states.update({e: _state(_boundary(clock[0]), estimate=True) for e in good})
    reader.read_all_external_state(data)
    assert data.price_stale_reason is not None

    states.update({e: _state(_boundary(clock[0])) for e in good})
    reader.read_all_external_state(data)
    assert data.price_stale_reason is None
    assert data.prices_available is True


def test_both_prices_stale_together_log_one_line(clock, caplog):
    states = {
        e: _state(START + 5 * MINUTE) for e in ("sensor.general", "sensor.feed_in")
    }
    reader = _reader(states)
    reader.read_all_external_state(CoordinatorData())
    clock[0] = START + 30 * MINUTE

    reader.read_all_external_state(CoordinatorData())
    reader.read_all_external_state(CoordinatorData())

    stale = [r.getMessage() for r in caplog.records if "stale" in r.getMessage()]
    assert len(stale) == 1
    assert "general price" in stale[0] and "feed-in price" in stale[0]


@pytest.mark.parametrize(("first", "then", "limit"), [(30, 5, 15), (5, 30, 40)])
def test_the_limit_follows_a_changed_interval_length(clock, first, then, limit):
    freshness = PriceFreshness()
    end = START + first * MINUTE
    _read(freshness, _state(end, start=START))
    newer = end + then * MINUTE
    _read(freshness, _state(newer, start=end))

    clock[0] = newer + limit * MINUTE
    assert _read(freshness, _state(newer)) is None
    clock[0] += MINUTE
    assert _read(freshness, _state(newer)) == newer
