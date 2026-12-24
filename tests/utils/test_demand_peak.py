"""The month's highest demand-window half-hour of grid import (issue #1419).

All numbers here are made up. ``Meter`` models a cloud-fed cumulative import
meter: it reports about every five minutes, and each report holds the energy
up to the last five-minute mark.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.localshift.utils.demand_peak import (
    DemandPeakTracker,
    billing_period,
)

TZ = ZoneInfo("Australia/Sydney")
WINDOW = (time(15), time(21))


def at(clock: str, day: str = "2026-06-10") -> float:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TZ).timestamp()


def hhmm(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, TZ).strftime("%H:%M")


class Load:
    """Grid import as steps of (from clock, kW), and its exact energy."""

    def __init__(self, *steps: tuple[str, float], day: str = "2026-06-10"):
        self.steps = [(at(clock, day), kw) for clock, kw in steps]

    def kwh(self, until: float) -> float:
        total = 0.0
        ends = [start for start, _ in self.steps[1:]] + [float("inf")]
        for (start, kw), end in zip(self.steps, ends, strict=True):
            total += kw * max(min(until, end) - start, 0.0) / 3600
        return total

    def kw_between(self, start: float) -> float:
        return 2 * (self.kwh(start + 1800) - self.kwh(start))


class Meter:
    def __init__(self, load: Load, first: float, period: int = 303):
        self.load = load
        self.next = first
        self.period = period
        self.value = 0.0
        self.reported = None

    def read(self, now: float):
        while self.next <= now:
            self.value = self.load.kwh(self.next // 300 * 300)
            self.reported = self.next
            self.next += self.period
        return self.reported, self.value


def run(
    tracker: DemandPeakTracker,
    meter: Meter,
    start: float,
    end: float,
    *,
    flag=None,
    reset_day: int = 1,
    window=WINDOW,
    skip=lambda now: False,
    down=lambda now: False,
):
    now = start
    while now <= end:
        if not skip(now):
            available = not down(now)
            if available:
                reported, value = meter.read(now)
                if reported is not None:
                    tracker.add_reading(reported, value, None)
            tracker.tick(
                now,
                available=available,
                flag=flag(now) if callable(flag) else flag,
                window=window,
                reset_day=reset_day,
            )
        now += 60


def naive_peak(load: Load, first: float, start: float, end: float):
    """The wrong way: the newest report at each half-hour mark, unshifted."""
    meter = Meter(load, first)
    marks = [meter.read(t)[1] for t in range(int(start), int(end) + 1, 1800)]
    deltas = [b - a for a, b in zip(marks, marks[1:], strict=False)]
    best = max(range(len(deltas)), key=deltas.__getitem__)
    return start + 1800 * best, 2 * deltas[best]


# A surge that starts mid half-hour and runs past the next mark.
SURGE = Load(
    ("13:00", 0.0),
    ("17:40", 3.2),
    ("17:55", 3.4),
    ("18:05", 0.6),
    ("20:00", 0.6),
    ("20:45", 0.0),
)
# One heavy half-hour late in the window.
LATE_PEAK = Load(
    ("13:00", 0.0),
    ("18:10", 0.8),
    ("18:30", 0.2),
    ("20:00", 2.4),
    ("20:30", 0.9),
)


@pytest.mark.parametrize("first_report", [30, 110, 190, 270])
@pytest.mark.parametrize(
    ("load", "peak_start"), [(SURGE, "17:30"), (LATE_PEAK, "20:00")]
)
def test_lagging_meter_lands_in_the_right_half_hour(load, peak_start, first_report):
    tracker = DemandPeakTracker(TZ)
    first = at("13:00") + first_report
    run(tracker, Meter(load, first), at("14:00"), at("22:00"))

    assert hhmm(tracker.peak_start) == peak_start
    assert tracker.peak_kw == pytest.approx(load.kw_between(at(peak_start)), abs=0.3)
    assert tracker.peak_is_lower_bound is False
    assert tracker.incomplete_count == 0
    assert tracker.meter_delay == 150


@pytest.mark.parametrize("load", [SURGE, LATE_PEAK])
def test_the_naive_read_gets_these_evenings_wrong(load):
    """Guards the fixtures: they must be able to tell the two methods apart."""
    truth = max(load.kw_between(at("15:00") + 1800 * i) for i in range(12))
    _start, kw = naive_peak(load, at("13:00") + 110, at("15:00"), at("22:00"))
    assert abs(kw - truth) > 0.3


def test_a_live_meter_is_not_shifted():
    load = Load(("13:00", 0.0), ("17:30", 4.0), ("18:00", 1.0), ("19:00", 0.0))

    class Live(Meter):
        def read(self, now):
            return now - 5, self.load.kwh(now - 5)

    tracker = DemandPeakTracker(TZ)
    run(tracker, Live(load, 0), at("14:00"), at("19:30"))

    assert tracker.meter_delay == 30
    assert hhmm(tracker.peak_start) == "17:30"
    assert tracker.peak_kw == pytest.approx(4.0, abs=0.1)


def test_amber_flag_overrides_the_configured_window():
    load = Load(("13:00", 5.0), ("15:00", 1.0), ("17:00", 0.0))
    tracker = DemandPeakTracker(TZ)
    run(
        tracker,
        Meter(load, at("13:00") + 100),
        at("13:00"),
        at("18:00"),
        flag=lambda now: at("15:00") <= now < at("21:00"),
    )
    assert hhmm(tracker.peak_start) in {"15:00", "15:30", "16:00", "16:30"}
    assert tracker.peak_kw == pytest.approx(1.0, abs=0.25)


def test_flag_blips_to_unknown_do_not_lose_a_half_hour():
    load = Load(("13:00", 0.0), ("17:00", 3.0), ("17:30", 0.0))
    tracker = DemandPeakTracker(TZ)
    run(
        tracker,
        Meter(load, at("13:00") + 100),
        at("14:00"),
        at("19:00"),
        # outside the configured window below, so only the flag can count it
        flag=lambda now: None if at("17:05") <= now < at("17:25") else True,
        window=(time(1), time(2)),
    )
    assert hhmm(tracker.peak_start) == "17:00"
    assert tracker.peak_kw == pytest.approx(3.0, abs=0.3)


def test_nothing_counts_when_the_flag_says_no_window():
    load = Load(("13:00", 3.0))
    tracker = DemandPeakTracker(TZ)
    run(tracker, Meter(load, at("13:00") + 100), at("14:00"), at("19:00"), flag=False)
    assert tracker.peak_kw is None
    assert tracker.incomplete_count == 0


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        ((time(17, 14), time(18)), "17:00"),  # 16 of 30 minutes inside
        ((time(17, 16), time(18)), "17:30"),  # 14 of 30 minutes inside
        ((time(23), time(17, 30)), "17:00"),  # window across midnight
    ],
)
def test_a_part_window_half_hour_counts_when_over_half_is_inside(window, expected):
    load = Load(("13:00", 0.0), ("17:00", 3.0), ("17:30", 2.0), ("18:00", 0.0))
    tracker = DemandPeakTracker(TZ)
    run(
        tracker,
        Meter(load, at("13:00") + 100),
        at("14:00"),
        at("19:00"),
        window=window,
    )
    assert hhmm(tracker.peak_start) == expected


def test_no_import_is_a_zero_peak_not_unknown():
    tracker = DemandPeakTracker(TZ)
    run(tracker, Meter(Load(("13:00", 0.0)), at("13:00")), at("14:00"), at("19:00"))
    assert tracker.peak_kw == 0.0
    assert tracker.incomplete_count == 0


def test_a_meter_that_only_reports_changes_closes_on_silence():
    """No report after the half-hour: an available, unchanged meter is zero."""

    class Silent(Meter):
        def read(self, now):
            stamp = min(now, at("17:20"))
            return stamp // 300 * 300 + 100, self.load.kwh(stamp // 300 * 300)

    load = Load(("13:00", 0.0), ("16:00", 2.0), ("16:30", 0.0))
    tracker = DemandPeakTracker(TZ)
    run(tracker, Silent(load, 0), at("14:00"), at("20:00"))
    assert tracker.incomplete_count == 0
    assert tracker.peak_kw == pytest.approx(2.0, abs=0.5)


def test_energy_arriving_after_a_stall_marks_the_quiet_half_hours_incomplete():
    class Stalled(Meter):
        def read(self, now):
            if now < at("18:30"):
                stamp = min(now, at("16:00"))
                return stamp, 0.0
            return now, 3.0

    tracker = DemandPeakTracker(TZ)
    run(tracker, Stalled(Load(("13:00", 0.0)), 0), at("14:00"), at("19:30"))
    assert tracker.incomplete_count >= 4
    assert tracker.peak_kw == pytest.approx(0.0, abs=0.01)


def test_downtime_marks_half_hours_incomplete_and_keeps_the_peak():
    load = Load(("13:00", 0.0), ("15:30", 2.0), ("16:00", 1.0), ("22:00", 0.0))
    tracker = DemandPeakTracker(TZ)
    meter = Meter(load, at("13:00") + 100)
    run(tracker, meter, at("14:00"), at("17:00"))
    before = tracker.peak_kw
    run(tracker, meter, at("19:00"), at("22:00"), skip=lambda now: False)

    assert tracker.peak_kw == before
    assert hhmm(tracker.peak_start) == "15:30"
    assert tracker.incomplete_count >= 3


def test_ha_down_for_the_whole_window_is_reported():
    load = Load(("13:00", 1.5))
    tracker = DemandPeakTracker(TZ)
    meter = Meter(load, at("13:00") + 100)
    run(tracker, meter, at("14:00"), at("14:30"))
    run(tracker, meter, at("22:00"), at("23:00"))

    assert tracker.incomplete_count == 12
    assert tracker.peak_kw is None


def test_a_short_restart_loses_nothing():
    load = Load(("13:00", 0.0), ("17:00", 2.0), ("18:00", 0.0))
    meter = Meter(load, at("13:00") + 100)
    first = DemandPeakTracker(TZ)
    run(first, meter, at("14:00"), at("17:12"))
    second = DemandPeakTracker(TZ, first.to_dict())
    run(second, meter, at("17:16"), at("19:00"))

    assert second.incomplete_count == 0
    assert second.peak_kw == pytest.approx(2.0, abs=0.2)


def test_an_incomplete_half_hour_over_the_peak_is_a_labelled_lower_bound():
    load = Load(
        ("13:00", 0.0),
        ("15:30", 1.0),
        ("16:00", 0.0),
        ("18:00", 6.0),
        ("18:30", 0.0),
    )
    meter = Meter(load, at("13:00") + 100)
    tracker = DemandPeakTracker(TZ)
    run(tracker, meter, at("14:00"), at("18:27"))
    # down from 18:27 until well after the half-hour's end
    run(tracker, meter, at("19:30"), at("20:30"))

    assert tracker.peak_is_lower_bound is True
    assert hhmm(tracker.peak_start) == "18:00"
    assert 1.5 < tracker.peak_kw <= 6.0
    assert tracker.incomplete_count >= 1


def test_a_complete_half_hour_replaces_a_lower_bound():
    load = Load(("13:00", 0.0), ("18:00", 3.0), ("18:30", 0.0), ("20:00", 5.0))
    meter = Meter(load, at("13:00") + 100)
    tracker = DemandPeakTracker(TZ)
    run(tracker, meter, at("14:00"), at("18:27"))
    run(tracker, meter, at("19:30"), at("21:00"))

    assert tracker.peak_is_lower_bound is False
    assert hhmm(tracker.peak_start) == "20:00"


def test_meter_unavailable_then_given_up_as_incomplete():
    load = Load(("13:00", 0.0))
    tracker = DemandPeakTracker(TZ)
    meter = Meter(load, at("13:00") + 100)
    run(
        tracker,
        meter,
        at("14:00"),
        at("23:59"),
        down=lambda now: now >= at("15:00"),
    )
    assert tracker.incomplete_count >= 4
    assert tracker.peak_kw is None


def test_a_meter_reset_is_never_read_as_negative_or_huge():
    tracker = DemandPeakTracker(TZ)
    for minute in range(2, 122, 5):
        now = at("15:00") + 60 * minute
        value, last_reset = (7.0 + minute * 0.01, "a")
        if minute >= 67:  # the reset falls between two reports around 16:00
            value, last_reset = ((minute - 67) * 0.01, "b")
        tracker.add_reading(now, value, last_reset)
        tracker.tick(now, available=True, flag=True, window=WINDOW, reset_day=1)

    assert tracker.peak_kw == pytest.approx(0.6, abs=0.05)
    assert tracker.incomplete_count >= 2  # both half-hours touching the reset


def test_the_peak_starts_again_on_the_reset_day():
    tracker = DemandPeakTracker(TZ)
    load = Load(("13:00", 0.0), ("17:00", 2.0), ("18:00", 0.0))
    run(
        tracker,
        Meter(load, at("13:00") + 100),
        at("14:00"),
        at("19:00"),
        reset_day=11,
    )
    assert tracker.peak_kw == pytest.approx(2.0, abs=0.2)
    assert tracker.period_start == date(2026, 5, 11)

    tracker.tick(
        at("00:01", "2026-06-11"),
        available=False,
        flag=None,
        window=WINDOW,
        reset_day=11,
    )
    assert tracker.peak_kw is None
    assert tracker.incomplete_count == 0
    assert tracker.period_start == date(2026, 6, 11)
    assert tracker.period_days == 30


def test_a_gap_over_the_reset_day_only_counts_the_new_period():
    load = Load(("13:00", 1.0))
    meter = Meter(load, at("13:00") + 100)
    tracker = DemandPeakTracker(TZ)
    run(tracker, meter, at("14:00"), at("15:10"), reset_day=12)
    later = at("22:00", "2026-06-12")
    run(tracker, meter, later, later + 600, reset_day=12)

    assert tracker.period_start == date(2026, 6, 12)
    assert tracker.incomplete_count == 12  # 12 June only, not 10 or 11 June
    assert tracker.peak_kw is None


def test_tracking_since_is_kept():
    tracker = DemandPeakTracker(TZ)
    tracker.tick(at("14:07"), available=False, flag=None, window=WINDOW, reset_day=1)
    again = DemandPeakTracker(TZ, tracker.to_dict())
    assert again.tracking_since == at("14:07")


@pytest.mark.parametrize(
    "day", ["2026-04-05", "2026-10-04"]
)  # both Sydney clock changes
def test_half_hours_stay_on_the_clock_across_daylight_saving(day):
    start = at("00:00", day)
    tracker = DemandPeakTracker(TZ)
    for step in range(0, 6 * 12):
        now = start + 300 * step
        tracker.add_reading(now, step * 0.1, None)
        tracker.tick(now, available=True, flag=True, window=WINDOW, reset_day=1)
    stamp = datetime.fromtimestamp(tracker.peak_start, TZ)
    assert stamp.minute in (0, 30)
    assert tracker.peak_kw == pytest.approx(1.2, abs=0.01)


@pytest.mark.parametrize(
    ("today", "reset_day", "start", "days"),
    [
        (date(2026, 6, 10), 1, date(2026, 6, 1), 30),
        (date(2026, 1, 5), 15, date(2025, 12, 15), 31),
        (date(2026, 2, 27), 31, date(2026, 1, 31), 28),
        (date(2026, 2, 28), 31, date(2026, 2, 28), 31),
        (date(2028, 2, 29), 30, date(2028, 2, 29), 30),
        (date(2026, 4, 30), 31, date(2026, 4, 30), 31),
    ],
)
def test_billing_period_copes_with_short_months(today, reset_day, start, days):
    first, after = billing_period(today, reset_day)
    assert first == start
    assert (after - first).days == days
    assert first <= today < after
    assert after - timedelta(days=1) >= today


def test_a_damaged_saved_record_starts_fresh():
    tracker = DemandPeakTracker(TZ, {"readings": "nonsense"})
    assert tracker.peak_kw is None
    assert tracker.to_dict()["readings"] == []
