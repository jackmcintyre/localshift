"""Pricing provider protocol and implementations."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .types import ForecastSlot

if TYPE_CHECKING:
    pass  # pragma: no cover

_LOGGER = logging.getLogger(__name__)


def missing_price_log_level(startup_grace_active: Callable[[], bool] | None) -> int:
    """Log level for missing price data (Issue #1205).

    DEBUG while HA is still starting (the price integration may not have
    created its entities yet), WARNING otherwise so a real outage stands out.
    """
    if startup_grace_active is not None and startup_grace_active():
        return logging.DEBUG
    return logging.WARNING


class PricingProvider(Protocol):
    """Protocol for pricing data providers.

    Implementations handle provider-specific differences:
    - Entity ID construction
    - Forecast data location and format
    - Spike detection logic
    """

    startup_grace_active: Callable[[], bool] | None

    @property
    def name(self) -> str:  # pragma: no cover
        """Provider identifier for logging/debugging."""
        ...

    def read_forecasts(  # pragma: no cover
        self, hass: HomeAssistant, price_entity_id: str
    ) -> list[ForecastSlot]:
        """Read and normalize forecast data from price entity.

        Args:
            hass: Home Assistant instance
            price_entity_id: The price sensor entity ID

        Returns:
            List of normalized ForecastSlot objects
        """
        ...

    def is_spike(self, forecast_entry: dict[str, Any]) -> bool:  # pragma: no cover
        """Check if a raw forecast entry represents a price spike.

        Args:
            forecast_entry: Raw forecast entry from provider

        Returns:
            True if this entry represents a spike
        """
        ...


class _ProviderMixin:
    """Shared helper methods for pricing providers."""

    _VALID_DURATIONS = (5, 15, 30)

    # Issue #1205: set by the coordinator. While it returns True (HA start-up,
    # before the price integration has created its entities) a missing
    # forecast is expected, so it is logged at DEBUG instead of WARNING.
    startup_grace_active: Callable[[], bool] | None = None

    def _log_no_forecasts(self, entity_id: str) -> None:
        """Log a missing forecast: DEBUG during start-up grace, else WARNING."""
        _LOGGER.log(
            missing_price_log_level(self.startup_grace_active),
            "No forecasts found for %s",
            entity_id,
        )

    def _normalize_slot(self, raw: dict[str, Any]) -> ForecastSlot:
        """Convert raw forecast dict to ForecastSlot."""
        duration = raw.get("duration")
        if duration is None:
            duration = self._infer_duration_minutes(raw)
        demand_window = raw.get("demand_window")
        return ForecastSlot(
            start_time=self._parse_timestamp(raw["start_time"]),
            duration=int(duration),
            per_kwh=float(raw["per_kwh"]),
            is_spike=self.is_spike(raw),
            source_type=self.name,  # type: ignore[attr-defined]
            estimate=raw.get("estimate"),
            demand_window=demand_window if isinstance(demand_window, bool) else None,
        )

    def is_spike(self, forecast_entry: dict[str, Any]) -> bool:
        """Check if entry is a spike. Amber and Amber Express both send
        spike_status (none/potential/spike); Express's demand_window flag is the
        tariff's demand-charge period, not a spike (#1104)."""
        return forecast_entry.get("spike_status") == "spike"

    def _infer_duration_minutes(self, raw: dict[str, Any]) -> int:
        """Infer slot duration from start_time/end_time timestamps.

        Returns the closest valid duration (5, 15, or 30 minutes),
        or 30 as fallback when end_time is missing or unparseable.
        """
        end_time_str = raw.get("end_time")
        if end_time_str is None:
            return 30
        try:
            start_dt = self._parse_timestamp(raw["start_time"])
            end_dt = self._parse_timestamp(end_time_str)
            delta_minutes = (end_dt - start_dt).total_seconds() / 60
            if delta_minutes <= 0:
                return 5
            return min(self._VALID_DURATIONS, key=lambda d: abs(d - delta_minutes))
        except (ValueError, TypeError, KeyError):
            return 30

    def _read_attribute(
        self, hass: HomeAssistant, entity_id: str, attr: str, default: Any
    ) -> Any:
        """Read an attribute from a Home Assistant entity."""
        state = hass.states.get(entity_id)
        if state is None:
            _LOGGER.debug("Entity not found: %s", entity_id)
            return default
        return state.attributes.get(attr, default)

    def _parse_timestamp(self, ts: str) -> datetime:
        """Parse ISO timestamp to timezone-aware datetime."""
        parsed = dt_util.parse_datetime(ts)
        if parsed is None:
            raise ValueError(f"Invalid timestamp: {ts}")
        return parsed


class AmberProvider(_ProviderMixin):
    """Amber pricing provider (the original Amber integration)."""

    @property
    def name(self) -> str:
        return "amber"

    def read_forecasts(
        self, hass: HomeAssistant, price_entity_id: str
    ) -> list[ForecastSlot]:
        """Read forecasts from separate forecast entity."""
        forecast_entity = price_entity_id.replace("_price", "_forecast")
        raw_forecasts = self._read_attribute(hass, forecast_entity, "forecasts", [])

        if not raw_forecasts:
            self._log_no_forecasts(forecast_entity)
            return []

        slots = []
        for raw in raw_forecasts:
            try:
                slots.append(self._normalize_slot(raw))
            except (KeyError, ValueError, TypeError) as e:
                _LOGGER.warning("Skipping malformed forecast slot: %s", e)
                continue
        return slots


_EXPRESS_PREFIX = "amber_express_"


def _express_entity_id(hass: HomeAssistant, entity_id: str) -> str:
    """The Amber Express spelling of a stored price entity id, if one exists.

    Amber Express names its entities ``<domain>.amber_express_<site>_<name>``
    where the older Amber integration used ``<domain>.<site>_<name>``. An id
    stored in the old spelling is mapped across by inserting the prefix, taking
    the site slug from the stored id itself. The prefixed id is used only when
    its state (or its ``_price_detailed`` state) exists, so a correct id, or one
    that is neither spelling, is never rewritten.
    """
    domain, _, object_id = entity_id.partition(".")
    if not object_id or object_id.startswith(_EXPRESS_PREFIX):
        return entity_id
    candidate = f"{domain}.{_EXPRESS_PREFIX}{object_id}"
    for probe in (candidate, candidate.replace("_price", "_price_detailed")):
        if hass.states.get(probe) is not None:
            return candidate
    return entity_id


class AmberExpressProvider(_ProviderMixin):
    """Amber Express pricing provider."""

    @property
    def name(self) -> str:
        return "amber_express"

    def read_forecasts(
        self, hass: HomeAssistant, price_entity_id: str
    ) -> list[ForecastSlot]:
        """Read forecasts from _price_detailed entity with fallback.

        Auto-corrects an entity ID stored in the older Amber spelling by adding the
        amber_express_ prefix, when the prefixed entity exists.
        """
        corrected = _express_entity_id(hass, price_entity_id)
        if corrected != price_entity_id:
            _LOGGER.warning(
                "Auto-correcting Express entity ID: %s → %s", price_entity_id, corrected
            )
            price_entity_id = corrected

        detailed_entity = price_entity_id.replace("_price", "_price_detailed")
        raw_forecasts = self._read_attribute(hass, detailed_entity, "forecasts", [])

        if not raw_forecasts:
            # amber_express v2.0.0 (2026-06-25) removed the separate
            # *_price_detailed entity and folded its forecast onto the main
            # price entity as a `detailedForecast` attribute, replacing the old
            # `forecasts` attribute. Slots retain start_time/end_time/duration/
            # per_kwh/demand_window, so _normalize_slot handles them unchanged.
            # NOTE: the simple `forecast` attribute ({time, value}, used by HAEO)
            # is NOT usable here — it lacks start_time/per_kwh and cannot be
            # normalized, which is what caused the KeyError-per-slot failure.
            _LOGGER.debug(
                "%s unavailable; reading detailedForecast from %s",
                detailed_entity,
                price_entity_id,
            )
            raw_forecasts = self._read_attribute(
                hass, price_entity_id, "detailedForecast", []
            )

        if not raw_forecasts:
            self._log_no_forecasts(price_entity_id)
            return []

        slots = []
        for raw in raw_forecasts:
            try:
                slots.append(self._normalize_slot(raw))
            except (KeyError, ValueError, TypeError) as e:
                _LOGGER.warning("Skipping malformed forecast slot: %s", e)
                continue
        return slots
