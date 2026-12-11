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

HOLD_PLATEAU_BAND_PCT = 3.0
"""Once recognised, the hold survives Tesla's brief charge bursts (seen live:
a few minutes at ~4 kW, a point of SOC, then idle again) until SOC rises this
far above where the hold began. A real resume of charging clears it."""


@dataclass
class TeslaHoldDetector:
    """Tracks the hold signature across evaluations."""

    candidate_since: datetime | None = None
    held_since: datetime | None = None
    plateau_soc: float | None = None

    @property
    def held(self) -> bool:
        return self.held_since is not None

    def reset(self) -> None:
        self.candidate_since = None
        self.held_since = None
        self.plateau_soc = None

    def update(
        self,
        now: datetime,
        soc: float | None,
        target: float | None,
        battery_kw: float | None,
        grid_kw: float | None,
    ) -> bool:
        """Feed one observation; return True while the hold is recognised."""
        if soc is None or target is None or battery_kw is None or grid_kw is None:
            return self.held
        if soc >= target:
            self.reset()
            return False

        signature = abs(battery_kw) <= HOLD_IDLE_KW and -grid_kw > HOLD_EXPORT_KW

        if self.held:
            if self.plateau_soc is not None and soc > (
                self.plateau_soc + HOLD_PLATEAU_BAND_PCT
            ):
                self.reset()
                return False
            return True

        if not signature:
            self.candidate_since = None
            return False
        if self.candidate_since is None:
            self.candidate_since = now
            return False
        if now - self.candidate_since >= HOLD_MIN_DURATION:
            self.held_since = now
            self.plateau_soc = soc
            return True
        return False
