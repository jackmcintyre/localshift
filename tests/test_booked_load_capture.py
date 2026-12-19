"""The booked load as handed to the planner is capturable and replayable (#1257)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.localshift.engine.booked_load import (
    LOAD_MARGIN,
    active_loads,
    booked_load_capture,
    with_booked_load,
)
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


class TestCaptureFunction:
    def test_nothing_booked_records_nothing(self):
        slots = _slots()
        assert booked_load_capture(slots, slots, []) is None
        assert booked_load_capture(slots, slots, None) is None
        done = [_booking(status="done")]
        assert booked_load_capture(slots, with_booked_load(slots, []), done) is None

    def test_records_per_slot_extra_and_each_bookings_window_and_energy(self):
        slots = _slots()
        bookings = [_booking()]
        after = with_booked_load(slots, active_loads(bookings))

        capture = booked_load_capture(slots, after, bookings)

        assert capture["margin"] == LOAD_MARGIN
        assert capture["bookings"] == [
            {
                "id": "abc123",
                "status": "booked",
                "start_at": "2026-02-16T11:00:00+11:00",
                "duration_min": 60,
                "est_kwh": 1.5,
            }
        ]
        assert sum(s["extra_kwh"] for s in capture["slots"]) == pytest.approx(
            1.5 * LOAD_MARGIN
        )
        assert [s["timestamp_iso"] for s in capture["slots"]] == [
            "2026-02-16T11:00:00+11:00",
            "2026-02-16T11:30:00+11:00",
        ]

    def test_appliance_names_never_enter_the_capture(self):
        slots = _slots()
        bookings = [_booking(name="secret-appliance")]
        after = with_booked_load(slots, active_loads(bookings))
        text = json.dumps(booked_load_capture(slots, after, bookings))
        assert "secret-appliance" not in text
        assert "name" not in text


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
        assert sum(s["extra_kwh"] for s in capture["slots"]) == pytest.approx(
            booking["est_kwh"] * LOAD_MARGIN, abs=1e-3
        )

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
