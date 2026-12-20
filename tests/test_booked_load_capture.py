"""The booked load as handed to the planner is capturable and replayable (#1257)."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.booked_load import (
    LOAD_MARGIN,
    active_loads,
    booked_load_capture,
    with_booked_load,
)
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.engine.types import SlotContext
from custom_components.localshift.sensors.bookings import BookingsSensor
from scripts import replay_plan_baseline as rpb

REPO = Path(__file__).resolve().parent.parent
CAPTURE = REPO / "simulations" / "scenarios" / "solar-discount-sizes-precharge.json"


def _slots(n=8, interval=30):
    start = datetime.fromisoformat("2026-02-16T10:00:00+11:00")
    return [
        SlotContext(
            slot_index=i,
            timestamp_iso=(start + timedelta(minutes=interval * i)).isoformat(),
            slot_interval_minutes=interval,
            buy_price=0.2,
            sell_price=0.05,
            solar_kwh=0.0,
            consumption_kwh=0.3,
            is_demand_window_slot=False,
        )
        for i in range(n)
    ]


def _booking(**over):
    base = {
        "id": "abc123",
        "name": "washer",
        "status": "booked",
        "start_at": "2026-02-16T11:00:00+11:00",
        "duration_min": 60,
        "est_kwh": 1.5,
    }
    return {**base, **over}


def booked_slots_extra(before, after):
    """Per-slot extra kWh laid on the slots (margin included, non-zero only)."""
    return [
        {
            "timestamp_iso": p.timestamp_iso,
            "extra_kwh": round(a.consumption_kwh - p.consumption_kwh, 4),
        }
        for p, a in zip(before, after, strict=True)
        if a.consumption_kwh != p.consumption_kwh
    ]


class TestCaptureFunction:
    def test_nothing_booked_records_nothing(self):
        assert booked_load_capture([]) is None
        assert booked_load_capture(None) is None
        assert booked_load_capture([_booking(status="done")]) is None

    def test_records_each_bookings_window_and_energy_but_no_slots(self):
        capture = booked_load_capture([_booking()])

        assert capture == {
            "margin": LOAD_MARGIN,
            "bookings": [
                {
                    "id": "abc123",
                    "status": "booked",
                    "start_at": "2026-02-16T11:00:00+11:00",
                    "duration_min": 60,
                    "est_kwh": 1.5,
                }
            ],
        }

    def test_per_slot_extra_is_the_margin_inclusive_share_of_each_slot(self):
        slots = _slots()
        bookings = [_booking()]
        after = with_booked_load(slots, active_loads(bookings))

        extra = booked_slots_extra(slots, after)

        assert sum(e["extra_kwh"] for e in extra) == pytest.approx(1.5 * LOAD_MARGIN)
        assert [e["timestamp_iso"] for e in extra] == [
            "2026-02-16T11:00:00+11:00",
            "2026-02-16T11:30:00+11:00",
        ]

    def test_appliance_names_never_enter_the_capture(self):
        text = json.dumps(booked_load_capture([_booking(name="secret-appliance")]))
        assert "secret-appliance" not in text
        assert "name" not in text


class _Builder:
    """Slots that roll forward with the clock, like the real builder's."""

    def __init__(self, **_):
        pass

    def build_slots(self, _data, now_dt=None):
        return _slots_from(now_dt), SimpleNamespace(
            all_solcast=[], next_demand_window_gap_min=None
        )


def _slots_from(start, n=12, interval=30):
    return [
        SlotContext(
            slot_index=i,
            timestamp_iso=(start + timedelta(minutes=interval * i)).isoformat(),
            slot_interval_minutes=interval,
            buy_price=0.2,
            sell_price=0.05,
            solar_kwh=0.0,
            consumption_kwh=0.3,
            is_demand_window_slot=False,
        )
        for i in range(n)
    ]


class _Spy:
    def __init__(self):
        self.seen = []

    def plan(self, inputs):
        self.seen.append(inputs.slots)
        raise RuntimeError("stop after the planner is called")


NOW = datetime.fromisoformat("2026-02-16T10:00:00+11:00")


def _facade(spy=None, builder=_Builder):
    return OptimizerFacade(spy or _Spy(), slot_builder_cls=builder)


def _data(bookings=(), soc=50.0):
    data = CoordinatorData()
    data.soc = soc
    data.load_bookings = list(bookings)
    return data


@pytest.mark.allow_swallowed_failure("inline_optimizer")
class TestFacadeCapture:
    def test_attribute_is_identical_across_ticks_while_a_booking_is_in_the_horizon(
        self,
    ):
        facade, data = _facade(), _data([_booking()])
        facade.run_inline(data, NOW, {})
        first = copy.deepcopy(data.booked_load_capture)
        facade.run_inline(data, NOW + timedelta(minutes=30), {})
        facade.run_inline(data, NOW + timedelta(minutes=45), {})

        assert first is not None
        assert data.booked_load_capture == first
        # The slots do shift with the clock, which is why they stay out of it.

    def test_replayed_slots_equal_the_slots_the_facade_handed_the_planner(self):
        live_spy, replay_spy = _Spy(), _Spy()
        live, live_data = _facade(live_spy), _data([_booking()])
        live.run_inline(live_data, NOW, {})

        # Replay: only the captured bookings, as input.booked_load carries them.
        replay_data = _data()
        replay_data.load_bookings = live_data.booked_load_capture["bookings"]
        replay = _facade(replay_spy)
        replay.run_inline(replay_data, NOW, {})

        assert [s.timestamp_iso for s in replay_spy.seen[0]] == [
            s.timestamp_iso for s in live_spy.seen[0]
        ]
        assert [s.consumption_kwh for s in replay_spy.seen[0]] == [
            s.consumption_kwh for s in live_spy.seen[0]
        ]
        extra = booked_slots_extra(_slots_from(NOW), live_spy.seen[0])
        assert (
            extra and booked_slots_extra(_slots_from(NOW), replay_spy.seen[0]) == extra
        )

    def test_an_early_return_clears_the_previous_capture(self):
        facade, data = _facade(), _data([_booking()])
        facade.run_inline(data, NOW, {})
        assert data.booked_load_capture is not None

        class NoSlots(_Builder):
            def build_slots(self, _data, now_dt=None):
                return [], SimpleNamespace(
                    all_solcast=[], next_demand_window_gap_min=None
                )

        facade._slot_builder_cls = NoSlots
        facade.run_inline(data, NOW, {})
        assert data.booked_load_capture is None

    def test_an_invalid_soc_clears_the_previous_capture(self):
        facade, data = _facade(), _data([_booking()])
        facade.run_inline(data, NOW, {})
        assert data.booked_load_capture is not None

        data.soc = None
        facade.run_inline(data, NOW, {})
        assert data.booked_load_capture is None


class TestSensorPublishesItUnrecorded:
    def test_attribute_is_unrecorded_and_read_from_the_coordinator(self):
        assert "booked_load" in BookingsSensor._unrecorded_attributes
        assert "bookings" in BookingsSensor._unrecorded_attributes
        sensor = BookingsSensor.__new__(BookingsSensor)
        sensor.coordinator = SimpleNamespace(
            bookings=None,
            data=SimpleNamespace(booked_load_capture={"margin": LOAD_MARGIN}),
        )
        assert sensor.extra_state_attributes == {
            "bookings": [],
            "booked_load": {"margin": LOAD_MARGIN},
        }


def _scenario(**input_extra):
    scenario = json.loads(CAPTURE.read_text())
    scenario["input"].update(input_extra)
    return scenario


class TestReplayRoundTrip:
    @pytest.fixture(scope="class")
    def booked(self):
        booking = _booking(start_at="2026-02-16T12:00:00+11:00")
        record = rpb.replay(_scenario(bookings=[booking]), "strict")
        return booking, record

    def test_the_plan_records_what_it_handed_the_planner(self, booked):
        booking, record = booked
        capture = record["booked_load"]
        assert [b["id"] for b in capture["bookings"]] == [booking["id"]]
        assert capture["margin"] == LOAD_MARGIN
        assert "slots" not in capture

    def test_a_capture_carrying_only_the_debug_attribute_replays_the_same_plan(
        self, booked
    ):
        _booking_in, live = booked
        # What export_replay_days writes from the live attribute: no raw
        # ``bookings`` key, just ``booked_load``.
        replayed = rpb.replay(_scenario(booked_load=live["booked_load"]), "strict")

        assert replayed["decisions"] == live["decisions"]
        assert replayed["booked_load"] == live["booked_load"]
        assert replayed["result"] == live["result"]

    def test_the_booking_actually_changes_the_plan_input(self, booked):
        _b, live = booked
        plain = rpb.replay(_scenario(), "strict")
        assert plain["decisions"] != live["decisions"]

    def test_a_capture_without_the_field_records_and_replays_as_before(self):
        plain = rpb.replay(_scenario(), "strict")
        assert "booked_load" not in plain
        assert rpb.replay(_scenario(), "strict") == plain
        assert rpb.compare(CAPTURE) == []


class TestLiveCapture:
    def test_live_booked_load_reads_the_unrecorded_attribute(self, monkeypatch):
        from scripts import export_replay_days as erd

        capture = {"margin": LOAD_MARGIN, "bookings": [_booking()]}
        paths = []

        def fake_get(url, token, path):
            paths.append(path)
            return {"state": "1", "attributes": {"booked_load": capture}}

        monkeypatch.setattr(erd, "api_get", fake_get)
        assert erd.live_booked_load("http://ha.invalid", "t") == capture
        assert paths == ["/api/states/sensor.localshift_bookings"]

    @pytest.mark.parametrize("attrs", [{}, {"booked_load": None}, {"bookings": []}])
    def test_nothing_booked_gives_none(self, monkeypatch, attrs):
        from scripts import export_replay_days as erd

        monkeypatch.setattr(
            erd, "api_get", lambda *a: {"state": "0", "attributes": attrs}
        )
        assert erd.live_booked_load("http://ha.invalid", "t") is None
