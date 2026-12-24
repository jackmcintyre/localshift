"""This billing month's highest half-hour of grid import (issue #1419).

A demand charge is set by one clock-aligned half-hour, so each half-hour's
energy is taken from the cumulative import meter. No Home Assistant calls here:
``sensors/demand.py`` feeds it readings and a once-a-minute tick.

**Late meters.** A cloud-fed meter reports energy some minutes after it was
used. The delay is taken to be half of the meter's own measured report
interval, and the meter is read at each half-hour mark plus that delay, with
linear interpolation between reports. A meter reporting every few seconds is
therefore hardly shifted, and one reporting every five minutes is shifted by
two and a half.

**Honesty.** A half-hour whose ends cannot be pinned down is counted as
incomplete. It can raise the peak only by energy that was certainly used
inside it, and then the peak is labelled a lower bound.
"""

from __future__ import annotations

from bisect import bisect_right
from calendar import monthrange
from datetime import date, datetime, time, tzinfo
from statistics import median
from typing import Any

HALF_HOUR = 1800
# Reports further apart than this do not pin a half-hour mark between them,
# unless so little energy passed that it cannot matter.
MAX_GAP = 900
SMALL_KWH = 0.1
# A meter not seen for this long was not being watched.
BLIND = 300
# Stop waiting for a report this long after a half-hour ended.
GIVE_UP = 6 * 3600
# Changes smaller than this say nothing about the report interval.
CADENCE_KWH = 0.01
CADENCE_SAMPLES = 24
CADENCE_MIN_SAMPLES = 3
DELAY_STEP = 30
MAX_READINGS = 2000


def billing_period(day: date, reset_day: int) -> tuple[date, date]:
    """Return the start of ``day``'s billing period and the start of the next.

    A reset day the month does not have falls on the month's last day.
    """

    def anchor(year: int, month: int) -> date:
        return date(year, month, min(max(reset_day, 1), monthrange(year, month)[1]))

    def month_after(year: int, month: int, step: int) -> tuple[int, int]:
        index = year * 12 + month - 1 + step
        return index // 12, index % 12 + 1

    start = anchor(day.year, day.month)
    if day < start:
        start = anchor(*month_after(day.year, day.month, -1))
    return start, anchor(*month_after(start.year, start.month, 1))


class DemandPeakTracker:
    """Running peak for one billing period, restorable after a restart."""

    def __init__(self, tz: tzinfo, saved: dict[str, Any] | None = None) -> None:
        self._tz = tz
        self._clear()
        if saved:
            try:
                self._restore(saved)
            except (KeyError, TypeError, ValueError):
                self._clear()

    def _clear(self) -> None:
        self._readings: list[tuple[float, float, int]] = []
        self._segment = 0
        self._last_reset: str | None = None
        self._gaps: list[float] = []
        self._last_change: float | None = None
        self._slots: dict[int, list[int]] = {}
        self._next_slot: int | None = None
        self._incomplete: list[int] = []
        self._quiet: list[int] = []
        self._peak: tuple[float, int, bool] | None = None
        self._watching_since: float | None = None
        self._last_seen: float | None = None
        self.period_start: date | None = None
        self.period_days = 0
        self.tracking_since: float | None = None

    # -- results --------------------------------------------------------------

    @property
    def peak_kw(self) -> float | None:
        """Average kW of the highest half-hour: its kWh times two."""
        return None if self._peak is None else 2 * self._peak[0]

    @property
    def peak_start(self) -> int | None:
        return None if self._peak is None else self._peak[1]

    @property
    def peak_is_lower_bound(self) -> bool:
        return self._peak is not None and self._peak[2]

    @property
    def incomplete_count(self) -> int:
        return len(self._incomplete)

    @property
    def meter_delay(self) -> int:
        """Seconds the meter is taken to run behind, from its report interval."""
        if len(self._gaps) < CADENCE_MIN_SAMPLES:
            return 0
        half = min(median(self._gaps), MAX_GAP) / 2
        return int(round(half / DELAY_STEP) * DELAY_STEP)

    # -- input ----------------------------------------------------------------

    def add_reading(self, stamp: float, kwh: float, last_reset: str | None) -> bool:
        """Take one meter report. Return False for one already taken."""
        if self._readings and stamp <= self._readings[-1][0]:
            return False
        if self._readings:
            previous_stamp, previous_kwh, _ = self._readings[-1]
            if last_reset != self._last_reset or kwh < previous_kwh - CADENCE_KWH:
                self._segment += 1
                self._last_change = None
            else:
                kwh = max(kwh, previous_kwh)
                self._note_cadence(stamp, kwh - previous_kwh)
                self._note_late_energy(stamp - previous_stamp, kwh - previous_kwh)
        self._quiet = []
        self._last_reset = last_reset
        self._readings.append((stamp, kwh, self._segment))
        del self._readings[:-MAX_READINGS]
        return True

    def _note_cadence(self, stamp: float, delta: float) -> None:
        if delta <= 0:
            return
        if delta < CADENCE_KWH:
            self._last_change = None
            return
        if self._last_change is not None and stamp - self._last_change <= MAX_GAP:
            self._gaps = [*self._gaps, stamp - self._last_change][-CADENCE_SAMPLES:]
        self._last_change = stamp

    def _note_late_energy(self, gap: float, delta: float) -> None:
        """A jump after silence: half-hours closed on that silence were not zero."""
        if gap <= MAX_GAP or delta <= SMALL_KWH:
            return
        since = self._readings[-1][0]
        late = [s for s in self._quiet if s + HALF_HOUR + self.meter_delay > since]
        self._incomplete = sorted({*self._incomplete, *late})

    def tick(
        self,
        now: float,
        *,
        available: bool,
        flag: bool | None,
        window: tuple[time, time],
        reset_day: int,
    ) -> bool:
        """Advance to ``now``. Return True when the saved record should change."""
        changed = False
        if self.tracking_since is None:
            self.tracking_since = now
            changed = True
        if available:
            if self._last_seen is None or now - self._last_seen > BLIND:
                self._watching_since = now
            self._last_seen = now
        changed |= self._roll_period(self._local(now).date(), reset_day)
        current = self._slot_start(now)
        if self._next_slot is None:
            self._next_slot = current
        while self._next_slot <= current:
            self._slots[self._next_slot] = [0, 0]
            self._next_slot += HALF_HOUR
            changed = True
        if flag is not None and current in self._slots:
            self._slots[current][0 if flag else 1] += 1
        changed |= self._close(now, available, window)
        return changed

    # -- half-hours -----------------------------------------------------------

    def _local(self, stamp: float) -> datetime:
        return datetime.fromtimestamp(stamp, self._tz)

    def _slot_start(self, stamp: float) -> int:
        local = self._local(stamp)
        return int(stamp) - (local.minute % 30) * 60 - local.second

    def _roll_period(self, today: date, reset_day: int) -> bool:
        start, after = billing_period(today, reset_day)
        self.period_days = (after - start).days
        if start == self.period_start:
            return False
        self.period_start = start
        first = int(datetime.combine(start, time(), self._tz).timestamp())
        self._slots = {s: v for s, v in self._slots.items() if s >= first}
        self._incomplete = [s for s in self._incomplete if s >= first]
        self._quiet = [s for s in self._quiet if s >= first]
        if self._peak is not None and self._peak[1] < first:
            self._peak = None
        if self._next_slot is not None:
            self._next_slot = max(self._next_slot, first)
        return True

    def _eligible(
        self, start: int, votes: list[int], window: tuple[time, time]
    ) -> bool:
        """Amber's flag for most of the half-hour, else the configured window.

        With no flag seen, the half-hour counts when its middle is inside the
        window, that is, when more than half of it is.
        """
        on, off = votes
        if on or off:
            return on >= off
        opens, closes = window
        middle = self._local(start + HALF_HOUR // 2).time()
        if opens <= closes:
            return opens <= middle < closes
        return middle >= opens or middle < closes

    def _close(self, now: float, available: bool, window: tuple[time, time]) -> bool:
        delay = self.meter_delay
        changed = False
        for start in sorted(self._slots):
            end = start + HALF_HOUR
            mark = end + delay
            if now < mark:
                break
            reported = bool(self._readings) and self._readings[-1][0] >= mark
            # Nothing new from a meter watched all along: nothing was imported.
            quiet = (
                not reported
                and available
                and self._watching_since is not None
                and self._watching_since <= start
                and now >= mark + MAX_GAP
            )
            if not (reported or quiet or now >= mark + GIVE_UP):
                continue
            votes = self._slots.pop(start)
            changed = True
            if not self._eligible(start, votes, window):
                continue
            first = self._value_at(start + delay, quiet)
            last = self._value_at(mark, quiet)
            if first is not None and last is not None and first[1] == last[1]:
                self._offer(last[0] - first[0], start, lower_bound=False)
                if quiet:
                    self._quiet.append(start)
            else:
                self._incomplete.append(start)
                certain = self._certain_kwh(start, end)
                if certain > 0:
                    self._offer(certain, start, lower_bound=True)
        if changed:
            self._prune(now)
        return changed

    def _offer(self, kwh: float, start: int, *, lower_bound: bool) -> None:
        if self._peak is None or kwh > self._peak[0]:
            self._peak = (max(kwh, 0.0), start, lower_bound)

    def _value_at(self, mark: float, quiet: bool) -> tuple[float, int] | None:
        """Meter value and segment at ``mark``, or None if it is not known."""
        index = bisect_right(self._readings, mark, key=lambda r: r[0])
        if index == 0:
            return None
        stamp, kwh, segment = self._readings[index - 1]
        if stamp == mark:
            return kwh, segment
        if index == len(self._readings):
            return (kwh, segment) if quiet else None
        next_stamp, next_kwh, next_segment = self._readings[index]
        if segment != next_segment:
            return (kwh, segment) if quiet else None
        if next_stamp - stamp > MAX_GAP and next_kwh - kwh > SMALL_KWH:
            return None
        share = (mark - stamp) / (next_stamp - stamp)
        return kwh + (next_kwh - kwh) * share, segment

    def _certain_kwh(self, start: int, end: int) -> float:
        """Energy certainly used inside the half-hour, from reports inside it.

        A report made at least one report interval after ``start`` already
        holds everything before it, and none holds anything after its own time.
        """
        earliest = start + max(2 * self.meter_delay, BLIND)
        spans: dict[int, tuple[float, float]] = {}
        for stamp, kwh, segment in self._readings:
            if earliest <= stamp <= end:
                low, _ = spans.get(segment, (kwh, kwh))
                spans[segment] = (low, kwh)
        return sum(high - low for low, high in spans.values())

    def _prune(self, now: float) -> None:
        oldest = min(self._slots, default=now) - HALF_HOUR
        keep = bisect_right(self._readings, oldest, key=lambda r: r[0]) - 1
        if keep > 0:
            del self._readings[:keep]

    # -- persistence ----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "readings": [list(r) for r in self._readings],
            "segment": self._segment,
            "last_reset": self._last_reset,
            "gaps": list(self._gaps),
            "last_change": self._last_change,
            "slots": {str(s): list(v) for s, v in self._slots.items()},
            "next_slot": self._next_slot,
            "incomplete": list(self._incomplete),
            "quiet": list(self._quiet),
            "peak": None if self._peak is None else list(self._peak),
            "watching_since": self._watching_since,
            "last_seen": self._last_seen,
            "period_start": (
                None if self.period_start is None else self.period_start.isoformat()
            ),
            "period_days": self.period_days,
            "tracking_since": self.tracking_since,
        }

    def _restore(self, saved: dict[str, Any]) -> None:
        def optional(kind, value):
            return None if value is None else kind(value)

        self._readings = [(float(t), float(k), int(s)) for t, k, s in saved["readings"]]
        self._segment = int(saved["segment"])
        self._last_reset = optional(str, saved["last_reset"])
        self._gaps = [float(g) for g in saved["gaps"]]
        self._last_change = optional(float, saved["last_change"])
        self._slots = {
            int(s): [int(on), int(off)] for s, (on, off) in saved["slots"].items()
        }
        self._next_slot = optional(int, saved["next_slot"])
        self._incomplete = [int(s) for s in saved["incomplete"]]
        self._quiet = [int(s) for s in saved["quiet"]]
        if saved["peak"] is not None:
            kwh, start, lower_bound = saved["peak"]
            self._peak = (float(kwh), int(start), bool(lower_bound))
        self._watching_since = optional(float, saved["watching_since"])
        self._last_seen = optional(float, saved["last_seen"])
        self.period_start = optional(date.fromisoformat, saved["period_start"])
        self.period_days = int(saved["period_days"])
        self.tracking_since = optional(float, saved["tracking_since"])
