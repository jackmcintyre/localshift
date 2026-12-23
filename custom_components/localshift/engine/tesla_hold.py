"""Recognise Tesla's midday charge hold (issue #1282).

Since about 8 Dec 2026 the Powerwall, in Self-Powered mode, stops charging at
about 78-80% from mid-morning to early afternoon and exports the surplus. It is
reported as Tesla's forecast-aware behaviour; Tesla has not documented it.

Without this, LocalShift reads the pause as a shortfall and its backstops force
a grid-allowed boost. The detector names it instead, so the facade can wait it
out and release it with a solar-only nudge as late as is safe.

Signs follow the Teslemetry sensors: battery power is negative while charging,
grid power is negative while exporting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

HOLD_MIN_DURATION = timedelta(minutes=15)
"""How long the hold signature must persist before it counts."""

HOLD_EXPORT_KW = 1.0
"""Export, in kW, above which surplus is plainly available to the battery."""

HOLD_IDLE_KW = 0.3
"""Battery power, in kW either way, that counts as 'about 0'."""

HOLD_BURST_KW = 1.0
"""A charge burst under this, while still exporting over ``HOLD_EXPORT_KW``,
does not restart the 15-minute clock if it ends within ``HOLD_BURST_MAX``.
Larger or longer bursts do: Tesla's behaviour here is not documented, so the
tolerance is deliberately narrow rather than fitted to guesses."""

HOLD_BURST_MAX = timedelta(minutes=2)
"""Longest small charge burst the 15-minute clock rides through."""

HOLD_MAX_GAP = timedelta(minutes=5)
"""A candidate not observed for longer than this restarts: the in-lock path
that feeds the detector may skip, and a stale start must not latch at once."""

HOLD_PLATEAU_BAND_PCT = 3.0
"""Once recognised, the hold survives Tesla's brief charge bursts (seen live:
a few minutes at ~4 kW, a point of SOC, then idle again) until SOC rises this
far above where the hold began. A real resume of charging clears it."""

HOLD_LOST_AFTER = timedelta(minutes=10)
"""Once recognised, the hold also ends when the idle-while-exporting signature has
been gone this long (Tesla resumed charging, or the export stopped), whether or not
SOC has moved. Bursts shorter than this are ridden through."""


@dataclass
class TeslaHoldDetector:
    """Tracks the hold signature across evaluations."""

    candidate_since: datetime | None = None
    held_since: datetime | None = None
    plateau_soc: float | None = None
    last_seen: datetime | None = None
    burst_since: datetime | None = None
    lost_since: datetime | None = None

    @property
    def held(self) -> bool:
        return self.held_since is not None

    def reset(self) -> None:
        self.candidate_since = None
        self.held_since = None
        self.plateau_soc = None
        self.last_seen = None
        self.burst_since = None
        self.lost_since = None

    def update(
        self,
        now: datetime,
        soc: float | None,
        target: float | None,
        battery_kw: float | None,
        grid_kw: float | None,
    ) -> bool:
        """Feed one observation; return True while the hold is recognised."""
        if soc is None or target is None:
            return self.held
        # Before the power check: at target the hold is over whatever else is
        # unreadable, and a hold kept past it re-latches the nudge every minute.
        if soc >= target:
            self.reset()
            return False
        if battery_kw is None or grid_kw is None:
            return self.held
        stale = self.last_seen is not None and now - self.last_seen > HOLD_MAX_GAP
        self.last_seen = now
        if stale and not self.held:
            self.candidate_since = None
            self.burst_since = None

        signature = abs(battery_kw) <= HOLD_IDLE_KW and -grid_kw > HOLD_EXPORT_KW

        if self.held:
            return self._still_held(now, soc, signature)

        if not signature:
            if self._small_burst(now, battery_kw, grid_kw):
                return False
            self.candidate_since = None
            self.burst_since = None
            return False
        self.burst_since = None
        if self.candidate_since is None:
            self.candidate_since = now
            return False
        if now - self.candidate_since >= HOLD_MIN_DURATION:
            self.held_since = now
            self.plateau_soc = soc
            return True
        return False

    def _still_held(self, now: datetime, soc: float, signature: bool) -> bool:
        """Keep a recognised hold, or end it: SOC off the plateau, or the signature
        gone for ``HOLD_LOST_AFTER`` (bursts shorter than that are ridden through)."""
        if self.plateau_soc is not None and soc > (
            self.plateau_soc + HOLD_PLATEAU_BAND_PCT
        ):
            self.reset()
            return False
        if signature:
            self.lost_since = None
            return True
        if self.lost_since is None:
            self.lost_since = now
        if now - self.lost_since >= HOLD_LOST_AFTER:
            self.reset()
            return False
        return True

    def _small_burst(self, now: datetime, battery_kw: float, grid_kw: float) -> bool:
        """True while a short, small charge burst interrupts a candidate."""
        if self.candidate_since is None:
            return False
        if not (-HOLD_BURST_KW < battery_kw < 0.0 and -grid_kw > HOLD_EXPORT_KW):
            return False
        if self.burst_since is None:
            self.burst_since = now
        return now - self.burst_since < HOLD_BURST_MAX
