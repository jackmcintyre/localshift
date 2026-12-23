"""Tell a stuck price feed from a price that has not moved (#1405).

A feed can stop updating while its entity stays available with the old price.
Neither the value nor ``last_reported`` shows it: Amber Express re-writes the
same state after a failed fetch. The interval does: a healthy feed's confirmed
``end_time`` keeps up with the clock, whatever the price is.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# Three 5-minute intervals past the newest confirmed one.
PRICE_STALE_AFTER = timedelta(minutes=15)
# A current interval cannot end later than this; 30-minute intervals plus the
# next one shown just early still fit.
_MAX_END_AHEAD = timedelta(minutes=65)


@dataclass
class _Feed:
    entity_id: str
    end: datetime
    stale: bool = False


class PriceFreshness:
    """Remembers, per price, the newest interval the feed has confirmed."""

    def __init__(self) -> None:
        """Start with no memory, as after a restart or reload."""
        self._feeds: dict[str, _Feed] = {}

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
        if feed is None:
            # The first reading counts confirmed or not. An impossible one must
            # not leave the check off, so it gets no more than the usual limit.
            feed = self._feeds[name] = _Feed(entity_id, end if plausible else now)
        elif (
            plausible
            and state.attributes.get("estimate") is not True
            and end > feed.end
        ):
            feed.end = end

        stale = now - feed.end > PRICE_STALE_AFTER
        if stale != feed.stale:
            feed.stale = stale
            if stale:
                _LOGGER.warning(
                    "Price feed stale: %s (%s) has had no confirmed price since %s. "
                    "Treating prices as unavailable.",
                    name,
                    entity_id,
                    dt_util.as_local(feed.end).strftime("%H:%M"),
                )
            else:
                _LOGGER.info("Price feed recovered: %s (%s).", name, entity_id)
        return feed.end if stale else None


def _parse_end(value: Any) -> datetime | None:
    """Return an aware end time, or None for anything else."""
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return dt_util.as_utc(value)
