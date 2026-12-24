"""Tell a stuck price feed from a price that has not moved (#1405).

A feed can stop updating while its entity stays available with the old price.
Neither the value nor ``last_reported`` shows it: Amber Express re-writes the
same state after a failed fetch. The interval does: a healthy feed's confirmed
``end_time`` keeps up with the clock, whatever the price is.

How far behind it runs depends on the billing interval. Amber's API spec says a
price is final only in the last five minutes of its interval, so on a 30-minute
site the newest confirmed end is up to about 25 minutes old in normal running.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# The least a price is allowed to lag: three 5-minute intervals.
PRICE_STALE_AFTER = timedelta(minutes=15)
# Added to the interval length where that is longer: 40 minutes on 30-minute sites.
_STALE_MARGIN = timedelta(minutes=10)
# A longer interval than this is not believed.
_MAX_LENGTH = timedelta(minutes=60)
# A current interval cannot end later than this; 30-minute intervals plus the
# next one shown just early still fit.
_MAX_END_AHEAD = timedelta(minutes=65)


@dataclass
class _Feed:
    entity_id: str
    end: datetime
    # Length of the newest accepted interval that could be measured.
    length: timedelta = timedelta(0)
    confirmed: bool = False
    stale: bool = False

    @property
    def limit(self) -> timedelta:
        """How far behind the clock the newest accepted end may be."""
        return max(PRICE_STALE_AFTER, self.length + _STALE_MARGIN)


class PriceFreshness:
    """Remembers, per price, the newest interval the feed has confirmed."""

    def __init__(self) -> None:
        """Start with no memory, as after a restart or reload."""
        self._feeds: dict[str, _Feed] = {}
        self._went_stale: list[str] = []
        self._recovered: list[str] = []

    def stale_since(self, name: str, entity_id: str, state: Any) -> datetime | None:
        """Take one reading and say since when the price has been stale.

        Args:
            name: Which price, for the logs ("general price").
            entity_id: The entity read; a new one starts clean.
            state: Its current state object, available.

        Returns:
            None while fresh, or when the entity carries no usable
            ``end_time`` (nothing to judge by). Otherwise the end of the
            newest confirmed interval.

        """
        feed = self._feeds.get(name)
        if feed is not None and feed.entity_id != entity_id:
            del self._feeds[name]
            feed = None

        end = _parse_end(state.attributes.get("end_time"))
        if end is None:
            self._feeds.pop(name, None)
            return None

        now = dt_util.now()
        plausible = end - now <= _MAX_END_AHEAD
        confirmed = state.attributes.get("estimate") is not True
        if feed is None:
            # The first reading counts confirmed or not. An impossible one must
            # not leave the check off, so it gets no more than the usual limit.
            feed = self._feeds[name] = _Feed(entity_id, now)
            if plausible:
                feed.end = end
                _measure(feed, state, end)
        elif plausible and end > feed.end and (confirmed or not feed.confirmed):
            # Until one price has been confirmed, estimates count too: a site
            # whose prices never lock would otherwise be stale for good.
            feed.end = end
            _measure(feed, state, end)
        feed.confirmed |= plausible and confirmed

        stale = now - feed.end > feed.limit
        if stale != feed.stale:
            feed.stale = stale
            if stale:
                since = dt_util.as_local(feed.end).strftime("%H:%M")
                self._went_stale.append(f"{name} ({entity_id}) since {since}")
            else:
                self._recovered.append(f"{name} ({entity_id})")
        return feed.end if stale else None

    def log_changes(self) -> None:
        """One line for the prices that went stale, one for those that came back."""
        if self._went_stale:
            _LOGGER.warning(
                "Price feed stale, no confirmed price: %s. "
                "Treating prices as unavailable.",
                ", ".join(self._went_stale),
            )
        if self._recovered:
            _LOGGER.info("Price feed recovered: %s.", ", ".join(self._recovered))
        self._went_stale, self._recovered = [], []


def _measure(feed: _Feed, state: Any, end: datetime) -> None:
    """Take the interval length from the reading, if it gives a believable one."""
    start = _parse_end(state.attributes.get("start_time"))
    if start is not None and timedelta(0) < end - start <= _MAX_LENGTH:
        feed.length = end - start


def _parse_end(value: Any) -> datetime | None:
    """Return an aware interval time, or None for anything else."""
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return dt_util.as_utc(value)
