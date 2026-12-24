"""This billing month's highest half-hour of grid import (issue #1419).

Each clock-aligned half-hour's energy comes from the cumulative import meter,
read at each mark plus the meter's delay (half its own report interval). A
half-hour whose ends cannot be pinned down is counted incomplete, not guessed.
No Home Assistant calls here: ``sensors/demand.py`` feeds it readings and ticks.
"""

from __future__ import annotations

from bisect import bisect_right
from calendar import monthrange
from dataclasses import asdict, dataclass, field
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
# The most a watched meter's first step after a silence may be and still be read
# as a load just begun: wrong by at most this much (1 kW for one half-hour).
SUDDEN_KWH = 0.5
# 100 A on three phases at 253 V is 76 kW: a faster rise is the meter, not the house.
MAX_PLAUSIBLE_KW = 80


def billing_period(day: date, reset_day: int) -> tuple[date, date]:
    """Return the start of ``day``'s billing period and the start of the next."""

    def anchor(months_on: int) -> date:
        year, month = divmod(day.year * 12 + day.month - 1 + months_on, 12)
        # A reset day the month does not have falls on its last day.
        last = monthrange(year, month + 1)[1]
        return date(year, month + 1, min(max(reset_day, 1), last))

    back = -1 if day < anchor(0) else 0
    return anchor(back), anchor(back + 1)


@dataclass
class _State:
    """What survives a restart, all plain JSON. Zero or empty means none yet."""

    readings: list = field(default_factory=list)  # [report time, kWh, segment]
    slots: list = field(default_factory=list)  # [start, votes on, votes off]
    peak: list = field(default_factory=list)  # [kWh, start]
    drop: list = field(default_factory=list)  # [kWh before, after, when] a fall
    gaps: list = field(default_factory=list)
    incomplete: list = field(default_factory=list)
    quiet: list = field(default_factory=list)
    last_reset: str = ""
    next_slot: int = 0
    period_first: int = 0
    last_change: float = 0.0
    watching_since: float = 0.0
    last_seen: float = 0.0
    tracking_since: float = 0.0


def _restore(saved: dict[str, Any]) -> _State:
    """Return the saved state, or raise if it is not the shape written here."""
    state, blank = _State(**saved), asdict(_State())
    if any(not isinstance(v, type(blank[k])) for k, v in asdict(state).items()) or any(
        len(row) != 3 for row in [*state.readings, *state.slots]
    ):
        raise TypeError("damaged demand peak record")
    return state


class DemandPeakTracker:
    """Running peak for one billing period, restorable after a restart."""

    def __init__(self, tz: tzinfo, saved: dict[str, Any] | None = None) -> None:
        self._tz = tz
        self._s = _State()
        self.period_days = 0
        # Not saved: after a restart the wait simply begins again.
        self._stale_since = 0.0
        if saved:
            try:
                self._s = _restore(saved)
            except (TypeError, ValueError):
                pass

    def to_dict(self) -> dict[str, Any]:
        return asdict(self._s)

    # -- results --------------------------------------------------------------

    @property
    def peak_kw(self) -> float | None:
        """Average kW of the highest half-hour: its kWh times two."""
        return 2 * self._s.peak[0] if self._s.peak else None

    @property
    def peak_start(self) -> int | None:
        return self._s.peak[1] if self._s.peak else None

    @property
    def peak_is_lower_bound(self) -> bool:
        """True when a half-hour of this period was missed, so could be higher."""
        s = self._s
        return bool(s.incomplete) or s.tracking_since > s.period_first

    @property
    def incomplete_count(self) -> int:
        return len(self._s.incomplete)

    @property
    def period_start(self) -> date | None:
        first = self._s.period_first
        return self._local(first).date() if first else None

    @property
    def tracking_since(self) -> float | None:
        return self._s.tracking_since or None

    @property
    def meter_delay(self) -> int:
        """Seconds the meter is taken to run behind, from its report interval."""
        if len(self._s.gaps) < CADENCE_MIN_SAMPLES:
            return 0
        half = min(median(self._s.gaps), MAX_GAP) / 2
        return int(round(half / DELAY_STEP) * DELAY_STEP)

    # -- input ----------------------------------------------------------------

    def add_reading(self, stamp: float, kwh: float, last_reset: str | None) -> bool:
        """Take one meter report. Return False for one not taken."""
        s = self._s
        last_reset = last_reset or ""
        segment = 0
        if s.readings:
            previous_stamp, previous_kwh, segment = s.readings[-1]
            if stamp <= previous_stamp:
                return False
            silence = stamp - previous_stamp
            reset = last_reset != s.last_reset
            unchanged = -CADENCE_KWH <= kwh - previous_kwh <= 0
            if unchanged and not reset and silence > MAX_GAP:
                # Back from silence with the old value: perhaps only restored,
                # so it is not believed until it has held as long again.
                self._stale_since = self._stale_since or stamp
                if stamp - self._stale_since < MAX_GAP:
                    return False
            # A fall long past is a counter that restarted, not a passing fault.
            if reset or (s.drop and stamp - s.drop[2] > GIVE_UP):
                s.drop = []
            if reset or self._is_fault(previous_kwh, kwh, stamp, silence):
                # No energy is ever measured across two segments.
                segment += 1
                s.last_change = 0.0
            else:
                kwh = max(kwh, previous_kwh)
                if (
                    silence > MAX_GAP
                    and SMALL_KWH < kwh - previous_kwh <= SUDDEN_KWH
                    and len(s.gaps) >= CADENCE_MIN_SAMPLES  # reports each change
                    and s.watching_since <= previous_stamp + BLIND
                    and stamp - s.last_seen <= BLIND
                ):
                    # Watched and unchanged, then a first small step: read it as
                    # if the meter had repeated itself one report earlier.
                    silence = max(2 * self.meter_delay, BLIND)
                    s.readings.append([stamp - silence, previous_kwh, segment])
                self._note_cadence(stamp, kwh - previous_kwh)
                self._note_late_energy(silence, kwh - previous_kwh)
        self._stale_since = 0.0
        s.quiet = []
        s.last_reset = last_reset
        s.readings.append([stamp, kwh, segment])
        return True

    def _is_fault(
        self, before: float, after: float, stamp: float, silence: float
    ) -> bool:
        """True when this step is the meter going wrong, not energy imported."""
        drop, step = self._s.drop, after - before
        if step < -CADENCE_KWH:
            high = max(drop[0], before) if drop else before
            self._s.drop = [high, after, stamp]
            return True
        recovered = False
        if drop and after >= drop[0] - CADENCE_KWH:
            # Back at the old level: in one step undoing most of the fall it is
            # the fault ending, in small steps it is real import.
            recovered = step > (drop[0] - drop[1]) / 2
            self._s.drop = []
        return recovered or step > MAX_PLAUSIBLE_KW * max(silence, BLIND) / 3600

    def _note_cadence(self, stamp: float, delta: float) -> None:
        s = self._s
        if delta <= 0:
            return
        if delta < CADENCE_KWH:
            s.last_change = 0.0
            return
        if stamp - s.last_change <= MAX_GAP:
            s.gaps = [*s.gaps, stamp - s.last_change][-CADENCE_SAMPLES:]
        s.last_change = stamp

    def _note_late_energy(self, silence: float, delta: float) -> None:
        """A jump after silence: half-hours closed on that silence were not zero."""
        if silence <= MAX_GAP or delta <= SMALL_KWH:
            return
        s = self._s
        since = s.readings[-1][0]
        late = [x for x in s.quiet if x + HALF_HOUR + self.meter_delay > since]
        s.incomplete = sorted({*s.incomplete, *late})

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
        s = self._s
        changed = not s.tracking_since
        s.tracking_since = s.tracking_since or now
        if available:
            if now - s.last_seen > BLIND:
                s.watching_since = now
            s.last_seen = now
        changed |= self._roll_period(now, reset_day)
        local = self._local(now)
        current = int(now) - (local.minute % 30) * 60 - local.second
        s.next_slot = s.next_slot or current
        while s.next_slot <= current:
            s.slots.append([s.next_slot, 0, 0])
            s.next_slot += HALF_HOUR
            changed = True
        if flag is not None and s.slots and s.slots[-1][0] == current:
            s.slots[-1][1 if flag else 2] += 1
        changed |= self._close(now, available, window)
        return changed

    # -- half-hours -----------------------------------------------------------

    def _local(self, stamp: float) -> datetime:
        return datetime.fromtimestamp(stamp, self._tz)

    def _roll_period(self, now: float, reset_day: int) -> bool:
        s = self._s
        start, after = billing_period(self._local(now).date(), reset_day)
        self.period_days = (after - start).days
        first = int(datetime.combine(start, time(), self._tz).timestamp())
        if first == s.period_first:
            return False
        dropped = bool(s.peak) and s.peak[1] < first
        # A moved reset day can reach back to days already let go of, or drop
        # the peak when later half-hours are already closed. Cover starts again.
        if first < s.period_first or (dropped and s.next_slot > first):
            s.tracking_since = now
        s.period_first = first
        s.slots = [slot for slot in s.slots if slot[0] >= first]
        s.incomplete = [x for x in s.incomplete if x >= first]
        s.quiet = [x for x in s.quiet if x >= first]
        if dropped:
            s.peak = []
        if s.next_slot:
            s.next_slot = max(s.next_slot, first)
        return True

    def _eligible(self, slot: list, window: tuple[time, time]) -> bool:
        """Amber's flag for most of the half-hour, else the configured window.

        With no flag seen, the half-hour counts when its middle is inside the
        window, that is, when more than half of it is.
        """
        start, on, off = slot
        if on or off:
            return on >= off
        opens, closes = window
        middle = self._local(start + HALF_HOUR // 2).time()
        if opens <= closes:
            return opens <= middle < closes
        return middle >= opens or middle < closes

    def _close(self, now: float, available: bool, window: tuple[time, time]) -> bool:
        s = self._s
        delay = self.meter_delay
        waiting = []
        for slot in s.slots:
            start = slot[0]
            mark = start + HALF_HOUR + delay
            reported = bool(s.readings) and s.readings[-1][0] >= mark
            # Nothing new from a meter watched all along: nothing was imported.
            quiet = (
                not reported
                and available
                and s.watching_since <= start
                and now >= mark + MAX_GAP
            )
            if now < mark or not (reported or quiet or now >= mark + GIVE_UP):
                waiting.append(slot)
                continue
            if not self._eligible(slot, window):
                continue
            first = self._value_at(start + delay, quiet)
            last = self._value_at(mark, quiet)
            if first and last and first[1] == last[1]:
                if not s.peak or last[0] - first[0] > s.peak[0]:
                    s.peak = [max(last[0] - first[0], 0.0), start]
                if quiet:
                    s.quiet.append(start)
            else:
                s.incomplete.append(start)
        if len(waiting) == len(s.slots):
            return False
        s.slots = waiting
        # Keep only the readings an open half-hour can still ask about.
        oldest = (waiting[0][0] if waiting else now) - HALF_HOUR
        keep = bisect_right(s.readings, oldest, key=lambda r: r[0]) - 1
        del s.readings[: max(keep, 0)]
        return True

    def _value_at(self, mark: float, quiet: bool) -> tuple[float, int] | None:
        """Meter value and segment at ``mark``, or None if it is not known."""
        readings = self._s.readings
        index = bisect_right(readings, mark, key=lambda r: r[0])
        if index == 0:
            return None
        stamp, kwh, segment = readings[index - 1]
        if stamp == mark:
            return kwh, segment
        if index == len(readings):
            return (kwh, segment) if quiet else None
        next_stamp, next_kwh, next_segment = readings[index]
        if segment != next_segment or (
            next_stamp - stamp > MAX_GAP and next_kwh - kwh > SMALL_KWH
        ):
            return None
        share = (mark - stamp) / (next_stamp - stamp)
        return kwh + (next_kwh - kwh) * share, segment
