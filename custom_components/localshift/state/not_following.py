"""Say so when the battery is not following (#1277, #1418).

Report only. Nothing that plans, picks a mode, writes to the Powerwall or
handles a Tesla override reads what this records.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..const import TESLEMETRY_EXPORT_PV_ONLY
from ..utils.entity_configs import stale_battery_inputs

if TYPE_CHECKING:  # pragma: no cover
    from ..coordinator.data import CoordinatorData

SELF_DRAINING = "self_draining"
STORM_WATCH = "storm_watch"

DESCRIPTIONS: dict[str | None, str] = {
    None: "Nothing detected",
    SELF_DRAINING: (
        "The battery is discharging into the grid although it is not set to"
        " export. Check the Tesla app."
    ),
    STORM_WATCH: (
        "Tesla Storm Watch is active, so the battery may not follow the plan."
        " You can opt out of this storm in the Tesla app."
    ),
}

# Under these export settings the battery should not be feeding the grid.
_NO_BATTERY_EXPORT = (TESLEMETRY_EXPORT_PV_ONLY, "never")
# Both the discharge and the grid export must exceed this.
_DRAIN_MIN_KW = 1.0
# A mode or export change takes the battery a few minutes to act on.
_SETTLE = timedelta(minutes=10)
_HOLD = timedelta(minutes=3)
# How long nothing is seen before the report is withdrawn, so it cannot flap.
_CLEAR_AFTER = timedelta(minutes=5)


class NotFollowingDetector:
    """Time the two conditions over the fast tick's one-minute samples."""

    def __init__(self) -> None:
        self._reason: str | None = None
        self._since: datetime | None = None
        self._settings: tuple[str, str] | None = None
        self._settings_since: datetime | None = None
        self._draining_since: datetime | None = None
        self._last_seen: datetime | None = None

    def update(self, data: CoordinatorData, now: datetime) -> bool:
        """Record the reason and start time on ``data``; True if it changed."""
        reported = self._reason
        reason = self._observe(data, now)
        if reason is not None:
            self._last_seen = now
            if reported is None:
                self._since = now
        elif self._last_seen is None or now - self._last_seen < _CLEAR_AFTER:
            return False
        else:
            self._since = None
        self._reason = reason
        data.battery_not_following_reason = reason
        data.battery_not_following_since = self._since
        return reason != reported

    def _observe(self, data: CoordinatorData, now: datetime) -> str | None:
        """Return what this sample shows. Anything unreadable shows nothing."""
        mode, export = data.operation_mode, data.allow_export
        if mode and export and (mode, export) != self._settings:
            self._settings, self._settings_since = (mode, export), now

        stale = bool(stale_battery_inputs(data.entity_health))
        if not stale and data.storm_watch_active is True:
            self._draining_since = None
            return STORM_WATCH

        draining = (
            not stale
            and bool(mode)
            and export in _NO_BATTERY_EXPORT
            and data.battery_power_available
            and data.grid_power_available
            and data.battery_power_kw > _DRAIN_MIN_KW
            and data.grid_power_kw < -_DRAIN_MIN_KW
        )
        # Once reported, a mode change that leaves it draining (a charge the
        # battery ignores) does not start the wait again.
        if draining and self._reason == SELF_DRAINING:
            return SELF_DRAINING
        since = self._settings_since
        if not draining or since is None or now - since < _SETTLE:
            self._draining_since = None
            return None
        self._draining_since = self._draining_since or now
        return SELF_DRAINING if now - self._draining_since >= _HOLD else None
