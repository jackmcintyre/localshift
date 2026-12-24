"""State reading functionality for external entities."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import (
    COMPARISON_MODE_ENABLED,
    CONF_COMPARISON_MODE,
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    CONF_PRICING_PRICE_SPIKE,
    CONF_SOLCAST_ACCURACY,
    CONF_SOLCAST_FORECAST_TODAY,
    CONF_SOLCAST_FORECAST_TOMORROW,
    CONF_TESLEMETRY_ALLOW_EXPORT,
    CONF_TESLEMETRY_BACKUP_RESERVE,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_GRID_POWER,
    CONF_TESLEMETRY_GRID_SERVICES,
    CONF_TESLEMETRY_LOAD_POWER,
    CONF_TESLEMETRY_OPERATION_MODE,
    CONF_TESLEMETRY_SOC,
    CONF_TESLEMETRY_SOLAR_POWER,
    CONF_TESLEMETRY_STORM_WATCH,
    CONF_WEATHER_ENTITY,
    DEFAULT_COMPARISON_MODE,
    DEFAULT_ENTITY_IDS,
    DEFAULT_PRICE_SLOT_MINUTES,
    DEFAULT_PRICING_DATA_SOURCE,
)
from ..coordinator.data import CoordinatorData
from ..pricing import (
    PRICING_SOURCE_AMBER,
    PRICING_SOURCE_AMBER_EXPRESS,
    PricingProvider,
)
from ..pricing.provider import AmberProvider, missing_price_log_level
from ..pricing.types import ForecastSlot
from ..utils.validation import EntityValidator
from .price_freshness import PriceFreshness

_LOGGER = logging.getLogger(__name__)


def _entity_health_status(data: CoordinatorData, config_key: str) -> str | None:
    """Return the validator's last status for an entity, or None if unchecked."""
    entry = data.entity_health.get(config_key)
    return entry.get("status") if isinstance(entry, dict) else None


def read_fresh_soc(
    hass: HomeAssistant, get_entity_id: Callable[[str], str]
) -> float | None:
    """Read the battery SOC straight from the HA state machine (cache bypass).

    The single implementation behind BatteryController.read_fresh_soc and
    ComputationEngine._read_fresh_soc (#980). Returns None when the entity is
    missing, unknown, unavailable or not a number.
    """
    try:
        state = hass.states.get(get_entity_id(CONF_TESLEMETRY_SOC))
        if state and state.state not in (None, "unknown", "unavailable"):
            return float(state.state)
    except (ValueError, TypeError, AttributeError):
        pass
    return None


class StateReader:
    """Handles reading state from external Home Assistant entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        entity_validator: EntityValidator,
        pricing_provider: PricingProvider | None = None,
        startup_grace_active: Callable[[], bool] | None = None,
    ) -> None:
        """Initialize the state reader."""
        self.hass = hass
        self.entry = entry
        self.entity_validator = entity_validator
        self.pricing_provider = pricing_provider
        # Issue #1205: True while HA is still starting and price entities may
        # not exist yet; missing-price warnings drop to DEBUG until it ends.
        self._startup_grace_active = startup_grace_active
        self._price_freshness = PriceFreshness()
        if pricing_provider is not None:
            pricing_provider.startup_grace_active = startup_grace_active

    def _get_entity_id(self, key: str) -> str:
        """Get a configured external entity ID by config key.

        Returns default from DEFAULT_ENTITY_IDS if key not in entry data
        (handles missing keys in existing config entries).

        The pricing keys default to "" (discovered in the config flow), so there
        is nothing to prefix here; an old-spelling stored id is mapped to its
        Amber Express form by the provider when that entity exists (#1362).
        """
        if key in self.entry.data:
            return self.entry.data[key]

        # Fallback to default if key not in entry data
        default = DEFAULT_ENTITY_IDS.get(key, "")

        return default

    def _read_float_optional(self, entity_id: str) -> float | None:
        """Read a float value from an entity's state, returning None if unavailable.

        This is used for price entities where we need to distinguish between
        a genuine $0 price and an unavailable entity.

        Returns:
            Float value if entity is available, None if unavailable or invalid.

        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    def _read_state(self, entity_id: str, default: str = "") -> str:
        """Read a string value from an entity's state."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return default
        return state.state

    def _read_bool(self, entity_id: str) -> bool:
        """Read a boolean value from an entity's state (on/off)."""
        return self._read_state(entity_id) == "on"

    def _read_bool_optional(self, entity_id: str) -> bool | None:
        """Read a boolean, returning None when the entity is unavailable.

        Used for the Tesla-override corroboration signals where we must
        distinguish "event not active" (off) from "signal unavailable" (None).
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return state.state == "on"

    def _read_attribute(self, entity_id: str, attr: str, default: Any = None) -> Any:
        """Read an attribute from an entity."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return default
        return state.attributes.get(attr, default)

    def _apply_price_freshness(
        self,
        data: CoordinatorData,
        general_price_entity: str,
        feed_in_price_entity: str,
    ) -> None:
        """Count a price whose feed has stopped updating as unavailable (#1405)."""
        reasons = []
        for name, entity_id in (
            ("general price", general_price_entity),
            ("feed-in price", feed_in_price_entity),
        ):
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                continue  # already counted as unavailable
            since = self._price_freshness.stale_since(name, entity_id, state)
            if since is not None:
                local = dt_util.as_local(since).strftime("%H:%M")
                reasons.append(f"{name} since {local}")
        self._price_freshness.log_changes()
        data.price_stale_reason = ", ".join(reasons) or None
        if reasons:
            data.prices_available = False

    def _read_shadow_prices(self) -> dict[str, Any]:
        """Read alternate price source for comparison mode.

        Issue #300: Read shadow prices when comparison mode is enabled.
        Derives shadow entity IDs by manipulating user's configured entity IDs.

        Returns:
            Dict with shadow prices and forecasts
        """
        current_source = self.entry.data.get(
            CONF_PRICING_DATA_SOURCE, DEFAULT_PRICING_DATA_SOURCE
        )

        # Get user's configured general price entity ID
        general_price_entity = self.entry.data.get(CONF_PRICING_GENERAL_PRICE, "")
        feed_in_price_entity = self.entry.data.get(CONF_PRICING_FEED_IN_PRICE, "")

        # Derive shadow entity IDs by toggling "amber_express_" prefix
        # Example: "sensor.<site>_general_price" <-> "sensor.amber_express_<site>_general_price"
        AMBER_EXPRESS_PREFIX = "amber_express_"

        def get_shadow_entity(entity_id: str, target_source: str) -> str:
            """Derive shadow entity ID based on target source."""
            if target_source == PRICING_SOURCE_AMBER_EXPRESS:
                # Add amber_express_ prefix if not present
                if AMBER_EXPRESS_PREFIX not in entity_id:
                    # Insert "amber_express_" after "sensor."
                    return entity_id.replace("sensor.", "sensor.amber_express_", 1)
                return entity_id
            else:
                # Remove amber_express_ prefix if present
                if AMBER_EXPRESS_PREFIX in entity_id:
                    return entity_id.replace(AMBER_EXPRESS_PREFIX, "", 1)
                return entity_id

        # Determine target source (the opposite of current)
        if current_source == PRICING_SOURCE_AMBER:
            shadow_source = PRICING_SOURCE_AMBER_EXPRESS
        else:
            shadow_source = PRICING_SOURCE_AMBER

        # Build shadow entity IDs
        shadow_general_entity = get_shadow_entity(general_price_entity, shadow_source)
        shadow_feed_in_entity = get_shadow_entity(feed_in_price_entity, shadow_source)

        shadow_general_price = self._read_float_optional(shadow_general_entity)
        shadow_feed_in_price = self._read_float_optional(shadow_feed_in_entity)

        # Read shadow forecasts - use provider if available
        if self.pricing_provider is not None:
            # The shadow entity is in the OTHER source's spelling, so it is read
            # as that source: the Express provider would map a base Amber id back
            # to its Express form and the shadow would equal the primary (#1362).
            shadow_provider = (
                AmberProvider()
                if shadow_source == PRICING_SOURCE_AMBER
                else self.pricing_provider
            )
            shadow_general_forecast = [
                asdict(slot)
                for slot in shadow_provider.read_forecasts(
                    self.hass, shadow_general_entity
                )
            ]
            shadow_feed_in_forecast = [
                asdict(slot)
                for slot in shadow_provider.read_forecasts(
                    self.hass, shadow_feed_in_entity
                )
            ]
        elif shadow_source == PRICING_SOURCE_AMBER_EXPRESS:
            # Amber Express embeds forecasts in price sensor attributes
            shadow_general_forecast = self._read_attribute(
                shadow_general_entity, "forecast", []
            )
            shadow_feed_in_forecast = self._read_attribute(
                shadow_feed_in_entity, "forecast", []
            )
        else:
            # For amber, need separate forecast entities - try to derive them
            shadow_general_forecast = self._read_attribute(
                shadow_general_entity.replace("_price", "_forecast"), "forecasts", []
            )
            shadow_feed_in_forecast = self._read_attribute(
                shadow_feed_in_entity.replace("_price", "_forecast"), "forecasts", []
            )

        return {
            "general_price_shadow": shadow_general_price or 0.0,
            "feed_in_price_shadow": shadow_feed_in_price or 0.0,
            "general_forecast_shadow": shadow_general_forecast or [],
            "feed_in_forecast_shadow": shadow_feed_in_forecast or [],
        }

    @staticmethod
    def _extract_price_and_time(
        entry: Any,
    ) -> tuple[float, datetime] | None:
        """Extract price and start_time from a forecast entry.

        Handles both ForecastSlot objects and legacy dict entries.

        Returns:
            Tuple of (price, start_time) or None if entry is invalid.

        """
        if hasattr(entry, "per_kwh") and hasattr(entry, "start_time"):
            if entry.per_kwh is None or entry.start_time is None:
                return None
            return (float(entry.per_kwh), entry.start_time)

        if isinstance(entry, dict):
            price = entry.get("per_kwh")
            if price is None:
                return None
            start_time_raw = entry.get("start_time")
            if start_time_raw is None:
                return None
            try:
                start_time = (
                    datetime.fromisoformat(start_time_raw)
                    if isinstance(start_time_raw, str)
                    else start_time_raw
                )
            except (ValueError, TypeError):
                return None
            return (float(price), start_time)

        return None

    def _calculate_current_day_average_price(
        self, forecast: list, now: datetime
    ) -> float:
        """Estimate a price for the hours beyond the supplied forecast.

        Duration-weight the valid slots that have not yet ended, so a brief
        spike only counts for its own length (#1311) and a stale feed whose
        first slot has just ended does not change the answer (#1329). If no
        slot is still running or upcoming, weight every valid slot instead.

        Args:
            forecast: List of forecast entries with per_kwh field
            now: Current datetime

        Returns:
            Average price in $/kWh, or default of $0.20 if no valid entries

        """
        all_sum = 0.0
        all_minutes = 0.0
        live_sum = 0.0
        live_minutes = 0.0
        for entry in forecast:
            result = self._extract_price_and_time(entry)
            if result is None:
                continue
            price, start_time = result
            duration = entry.get("duration", DEFAULT_PRICE_SLOT_MINUTES)
            if (
                not math.isfinite(price)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration <= 0
            ):
                continue
            all_sum += price * duration
            all_minutes += duration
            start_time = self._normalize_tz(start_time, now)
            if start_time + timedelta(minutes=duration) > now:
                live_sum += price * duration
                live_minutes += duration

        if live_minutes:
            return live_sum / live_minutes
        return all_sum / all_minutes if all_minutes else 0.20

    @staticmethod
    def _get_last_entry_timing(
        last_entry: Any,
    ) -> tuple[datetime, int] | None:
        """Extract start_time and duration from the last forecast entry.

        Returns:
            Tuple of (last_time, last_duration) or None if invalid.

        """
        if hasattr(last_entry, "start_time") and hasattr(last_entry, "duration"):
            last_duration = last_entry.duration
            if not isinstance(last_duration, (int, float)):
                return None
            return (last_entry.start_time, int(last_duration))

        if isinstance(last_entry, dict):
            last_time_str = last_entry.get("start_time")
            if not last_time_str:
                return None
            try:
                last_time = (
                    datetime.fromisoformat(last_time_str)
                    if isinstance(last_time_str, str)
                    else last_time_str
                )
            except (ValueError, TypeError):
                return None
            return (last_time, last_entry.get("duration", DEFAULT_PRICE_SLOT_MINUTES))

        return None

    @staticmethod
    def _dict_to_forecast_slot(entry: dict) -> ForecastSlot | None:
        """Convert a dict to a ForecastSlot, returning None if invalid."""
        try:
            start_time = entry.get("start_time")
            if isinstance(start_time, str):
                start_time = datetime.fromisoformat(start_time)
            if start_time is None:
                return None
            return ForecastSlot(
                start_time=start_time,
                duration=entry.get("duration", DEFAULT_PRICE_SLOT_MINUTES),
                per_kwh=entry.get("per_kwh", 0.0),
                is_spike=entry.get("is_spike", False),
                source_type=entry.get("source_type", "unknown"),
            )
        except (ValueError, TypeError, KeyError):
            return None

    @staticmethod
    def _normalize_tz(
        dt_value: datetime,
        reference: datetime,
    ) -> datetime:
        """Align timezone awareness of dt_value to match reference."""
        if reference.tzinfo is not None and dt_value.tzinfo is None:
            return dt_value.replace(tzinfo=reference.tzinfo)
        if reference.tzinfo is None and dt_value.tzinfo is not None:
            return dt_value.replace(tzinfo=None)
        return dt_value

    def _extend_forecast_with_assumed_prices(
        self, forecast: list, now: datetime, assumed_price: float
    ) -> list:
        """Extend forecast to guarantee 24-hour planning horizon.

        Issue #632: Ensures optimizer can see tomorrow's solar opportunities
        even when price forecast (e.g., Amber free tier) provides only ~16 hours.
        Issue #300: Returns ForecastSlot objects consistently.

        Args:
            forecast: List of ForecastSlot objects
            now: Current datetime
            assumed_price: Price to use for extended entries ($/kWh)

        Returns:
            Extended forecast list with synthetic ForecastSlot entries added if needed

        """
        if not forecast:
            return []

        timing = self._get_last_entry_timing(forecast[-1])
        if timing is None:
            return forecast
        last_time, last_duration = timing

        target_time = now + timedelta(hours=24)
        last_entry_end = self._normalize_tz(
            last_time + timedelta(minutes=last_duration),
            now,
        )

        # If forecast already covers 24h, return unchanged
        if last_entry_end >= target_time:
            return forecast

        # Convert input to ForecastSlot objects if needed
        extended: list[ForecastSlot] = []
        for entry in forecast:
            if isinstance(entry, ForecastSlot):
                extended.append(entry)
            elif isinstance(entry, dict):
                slot = self._dict_to_forecast_slot(entry)
                if slot is not None:
                    extended.append(slot)

        # Calculate correct start time for first extension slot
        current_time = last_entry_end

        while current_time < target_time:
            extended.append(
                ForecastSlot(
                    start_time=current_time,
                    duration=30,
                    per_kwh=assumed_price,
                    is_spike=False,
                    source_type="extended",
                )
            )
            current_time += timedelta(minutes=30)

        return extended

    def _read_legacy_forecasts(
        self,
        data: CoordinatorData,
        pricing_source: str,
        general_price_entity: str,
        feed_in_price_entity: str,
    ) -> None:
        """Read forecasts directly from entities without pricing provider.

        Legacy fallback for when no pricing provider is configured.
        Handles both Amber Express (detailed entities) and standard forecast sensors.
        """
        if pricing_source == PRICING_SOURCE_AMBER_EXPRESS:
            general_detailed = general_price_entity.replace("_price", "_price_detailed")
            feed_in_detailed = feed_in_price_entity.replace("_price", "_price_detailed")

            general_forecast = self._read_attribute(general_detailed, "forecasts", [])
            feed_in_forecast = self._read_attribute(feed_in_detailed, "forecasts", [])

            if not general_forecast:
                _LOGGER.warning(
                    "Amber Express detailed entity '%s' has no forecasts, "
                    "falling back to simple entity. Spike detection may be limited.",
                    general_detailed,
                )
                general_forecast = self._read_attribute(
                    general_price_entity, "forecast", []
                )
            if not feed_in_forecast:
                _LOGGER.warning(
                    "Amber Express detailed entity '%s' has no forecasts, "
                    "falling back to simple entity. Spike detection may be limited.",
                    feed_in_detailed,
                )
                feed_in_forecast = self._read_attribute(
                    feed_in_price_entity, "forecast", []
                )

            data.general_forecast = general_forecast or []
            data.feed_in_forecast = feed_in_forecast or []
        else:
            data.general_forecast = (
                self._read_attribute(
                    self._get_entity_id(CONF_PRICING_GENERAL_FORECAST),
                    "forecasts",
                    [],
                )
                or []
            )
            data.feed_in_forecast = (
                self._read_attribute(
                    self._get_entity_id(CONF_PRICING_FEED_IN_FORECAST),
                    "forecasts",
                    [],
                )
                or []
            )

    def _read_solcast_forecast_list(self, entity_id: str) -> list[dict[str, Any]]:
        """Read Solcast forecast list using resilient attribute fallbacks."""
        state = self.hass.states.get(entity_id)
        if state is None:
            _LOGGER.debug("Solcast entity not found: %s", entity_id)
            # Fallback: auto-discover a likely Solcast sensor
            discovered = self._discover_solcast_entity(entity_id)
            if discovered:
                state = self.hass.states.get(discovered)
                _LOGGER.debug(
                    "Using discovered Solcast entity %s for %s", discovered, entity_id
                )
            else:
                return []

        if state.state in ("unknown", "unavailable"):
            _LOGGER.debug("Solcast entity unavailable: %s (%s)", entity_id, state.state)
            return []

        # Different Solcast versions expose different attribute names
        for attr_name in ("detailedForecast", "detailedHourly", "forecast"):
            value = state.attributes.get(attr_name)
            if isinstance(value, list) and value:
                # Debug: log the data structure for first few entries
                _LOGGER.debug(
                    "SOLAR_DEBUG: %s using attribute '%s' with %d entries",
                    entity_id,
                    attr_name,
                    len(value),
                )
                if value:
                    _LOGGER.debug(
                        "SOLAR_DEBUG: %s first entry keys: %s",
                        entity_id,
                        list(value[0].keys())
                        if isinstance(value[0], dict)
                        else type(value[0]),
                    )
                    # Log sample values from first entry
                    if isinstance(value[0], dict):
                        _LOGGER.debug(
                            "SOLAR_DEBUG: %s first entry sample: period_start=%s, pv_estimate=%s, pv_estimate10=%s",
                            entity_id,
                            value[0].get("period_start") or value[0].get("start"),
                            value[0].get("pv_estimate"),
                            value[0].get("pv_estimate10"),
                        )
                return value

        _LOGGER.debug(
            "No usable Solcast forecast list on %s. Attribute keys: %s",
            entity_id,
            sorted(state.attributes.keys()),
        )
        return []

    def _read_solcast_analysis(
        self,
        data: CoordinatorData,
        today_entity: str,
        tomorrow_entity: str,
    ) -> None:
        """Extract Solcast v4.5.1 analysis attributes and MAPE sensor.

        Issue #778: Extracts confidence scores, estimate10/90 spreads, and
        accuracy metrics from Solcast entities for risk-based planning.

        Args:
            data: CoordinatorData instance to populate
            today_entity: Entity ID for today's forecast
            tomorrow_entity: Entity ID for tomorrow's forecast

        """
        from ..forecast.solcast_analysis import extract_analysis_from_entity
        from ..utils.entity_configs import STALENESS_THRESHOLDS

        # Extract analysis from forecast entities
        data.solcast_analysis_today = extract_analysis_from_entity(
            self.hass,
            today_entity,
            stale_threshold=STALENESS_THRESHOLDS.get(CONF_SOLCAST_FORECAST_TODAY),
        )
        data.solcast_analysis_tomorrow = extract_analysis_from_entity(
            self.hass,
            tomorrow_entity,
            stale_threshold=STALENESS_THRESHOLDS.get(CONF_SOLCAST_FORECAST_TOMORROW),
        )

        # Read Solcast MAPE accuracy sensor if available
        accuracy_entity = self._get_entity_id(CONF_SOLCAST_ACCURACY)
        if accuracy_state := self.hass.states.get(accuracy_entity):
            try:
                if accuracy_state.state not in ("unknown", "unavailable"):
                    data.solcast_mape = float(accuracy_state.state)
            except (ValueError, TypeError):
                _LOGGER.debug(
                    "Failed to parse Solcast MAPE from %s: %s",
                    accuracy_entity,
                    accuracy_state.state,
                )

        # Calculate average confidence for diagnostic purposes
        if data.solcast_analysis_today:
            data.avg_confidence_today = data.solcast_analysis_today.day_confidence
        if data.solcast_analysis_tomorrow:
            data.avg_confidence_tomorrow = data.solcast_analysis_tomorrow.day_confidence

        # Identify low confidence periods (< 0.7 threshold)
        data.low_confidence_periods = []
        for analysis in (data.solcast_analysis_today, data.solcast_analysis_tomorrow):
            if analysis and analysis.intervals:
                for interval in analysis.intervals:
                    if interval.confidence < 0.7:
                        data.low_confidence_periods.append((
                            interval.period_start,
                            interval.confidence,
                        ))

        _LOGGER.debug(
            "Solcast analysis: today_confidence=%.2f, tomorrow_confidence=%.2f, "
            "mape=%s, low_confidence_periods=%d",
            data.avg_confidence_today,
            data.avg_confidence_tomorrow,
            data.solcast_mape if data.solcast_mape is not None else "N/A",
            len(data.low_confidence_periods),
        )

    def _discover_solcast_entity(self, requested_entity_id: str) -> str | None:
        """Try to discover a Solcast forecast sensor when configured ID is missing."""
        hint = "tomorrow" if "tomorrow" in requested_entity_id else "today"
        candidates = []

        for st in self.hass.states.async_all("sensor"):
            attrs = st.attributes
            has_forecast_list = any(
                isinstance(attrs.get(name), list)
                for name in ("detailedForecast", "detailedHourly", "forecast")
            )
            if not has_forecast_list:
                continue
            entity_id = st.entity_id.lower()
            if "solcast" in entity_id or "forecast" in entity_id:
                candidates.append(st.entity_id)

        if not candidates:
            return None

        # Prefer matching today/tomorrow hint
        for entity_id in candidates:
            if hint in entity_id.lower():
                return entity_id

        return candidates[0]

    def read_all_external_state(self, data: CoordinatorData) -> None:
        """Read current state of all monitored external entities.

        Populates the provided CoordinatorData instance with all raw values.
        """

        # Teslemetry
        grid_raw = self._read_float_optional(
            self._get_entity_id(CONF_TESLEMETRY_GRID_POWER)
        )
        data.grid_power_available = grid_raw is not None
        data.grid_power_kw = grid_raw if grid_raw is not None else 0.0
        battery_raw = self._read_float_optional(
            self._get_entity_id(CONF_TESLEMETRY_BATTERY_POWER)
        )
        data.battery_power_available = battery_raw is not None
        data.battery_power_kw = battery_raw if battery_raw is not None else 0.0
        solar_raw = self._read_float_optional(
            self._get_entity_id(CONF_TESLEMETRY_SOLAR_POWER)
        )
        data.solar_power_available = solar_raw is not None
        data.solar_power_kw = solar_raw if solar_raw is not None else 0.0
        load_raw = self._read_float_optional(
            self._get_entity_id(CONF_TESLEMETRY_LOAD_POWER)
        )
        data.load_power_available = load_raw is not None
        data.load_power_kw = load_raw if load_raw is not None else 0.0
        soc_raw = self._read_float_optional(self._get_entity_id(CONF_TESLEMETRY_SOC))
        data.soc_available = soc_raw is not None
        data.soc = soc_raw if soc_raw is not None else 0.0
        data.operation_mode = self._read_state(
            self._get_entity_id(CONF_TESLEMETRY_OPERATION_MODE)
        )
        data.backup_reserve = self._read_float_optional(
            self._get_entity_id(CONF_TESLEMETRY_BACKUP_RESERVE)
        )
        data.allow_export = self._read_state(
            self._get_entity_id(CONF_TESLEMETRY_ALLOW_EXPORT)
        )
        # Tesla override corroboration signals (tri-state; None when unavailable)
        data.grid_services_active = self._read_bool_optional(
            self._get_entity_id(CONF_TESLEMETRY_GRID_SERVICES)
        )
        data.storm_watch_active = self._read_bool_optional(
            self._get_entity_id(CONF_TESLEMETRY_STORM_WATCH)
        )

        # Pricing - read prices with unavailable detection
        # Issue #330: Track price availability to prevent incorrect mode decisions
        general_price_entity = self._get_entity_id(CONF_PRICING_GENERAL_PRICE)
        feed_in_price_entity = self._get_entity_id(CONF_PRICING_FEED_IN_PRICE)

        general_price_raw = self._read_float_optional(general_price_entity)
        feed_in_price_raw = self._read_float_optional(feed_in_price_entity)

        # Track if prices are available (Issue #330)
        # If either price is unavailable, we should not make grid charging decisions
        data.prices_available = (
            general_price_raw is not None and feed_in_price_raw is not None
        )

        if general_price_raw is None:
            _LOGGER.log(
                missing_price_log_level(self._startup_grace_active),
                "General price entity '%s' is unavailable - prices_available=False. "
                "Grid charging decisions will be deferred. Check entity configuration.",
                general_price_entity,
            )
            data.general_price = 0.0
        else:
            data.general_price = general_price_raw

        if feed_in_price_raw is None:
            _LOGGER.log(
                missing_price_log_level(self._startup_grace_active),
                "Feed-in price entity '%s' is unavailable - prices_available=False. "
                "Grid charging decisions will be deferred. Check entity configuration.",
                feed_in_price_entity,
            )
            data.feed_in_price = 0.0
        else:
            data.feed_in_price = feed_in_price_raw

        # Issue #1405: a feed that has stopped updating is no better than none.
        self._apply_price_freshness(data, general_price_entity, feed_in_price_entity)

        if data.prices_available:
            _LOGGER.debug(
                "Price entities available: buy=$%.3f/kWh, sell=$%.3f/kWh",
                data.general_price,
                data.feed_in_price,
            )
        data.price_spike = self._read_bool(
            self._get_entity_id(CONF_PRICING_PRICE_SPIKE)
        )
        flag = self._read_attribute(general_price_entity, "estimate")
        data.price_estimate = flag if isinstance(flag, bool) else None

        # Issue #300: Read forecasts via pricing provider abstraction
        pricing_source = self.entry.data.get(
            CONF_PRICING_DATA_SOURCE, DEFAULT_PRICING_DATA_SOURCE
        )
        if self.pricing_provider is not None:
            # Use pricing provider to read forecasts, assign directly (ForecastSlot type)
            general_slots = self.pricing_provider.read_forecasts(
                self.hass, general_price_entity
            )
            feed_in_slots = self.pricing_provider.read_forecasts(
                self.hass, feed_in_price_entity
            )
            # Assign ForecastSlot lists directly to CoordinatorData
            data.general_forecast = general_slots
            data.feed_in_forecast = feed_in_slots
        else:
            # Fallback: Read forecasts directly from entities (legacy behavior)
            self._read_legacy_forecasts(
                data, pricing_source, general_price_entity, feed_in_price_entity
            )

        # Issue #632: Extend forecasts to 24 hours if needed
        # This ensures the optimizer can see tomorrow's solar opportunities
        # even when price forecast (e.g., Amber free tier) provides only ~16 hours
        now_dt = dt_util.now()
        if data.general_forecast:
            avg_buy_price = self._calculate_current_day_average_price(
                data.general_forecast, now_dt
            )
            data.general_forecast = self._extend_forecast_with_assumed_prices(
                data.general_forecast, now_dt, avg_buy_price
            )
            _LOGGER.debug(
                "Extended general_forecast to %d entries using avg price $%.3f/kWh",
                len(data.general_forecast),
                avg_buy_price,
            )

        if data.feed_in_forecast:
            avg_sell_price = self._calculate_current_day_average_price(
                data.feed_in_forecast, now_dt
            )
            data.feed_in_forecast = self._extend_forecast_with_assumed_prices(
                data.feed_in_forecast, now_dt, avg_sell_price
            )
            _LOGGER.debug(
                "Extended feed_in_forecast to %d entries using avg price $%.3f/kWh",
                len(data.feed_in_forecast),
                avg_sell_price,
            )

        # Issue #300: Read shadow prices for comparison mode
        comparison_mode = self.entry.data.get(
            CONF_COMPARISON_MODE, DEFAULT_COMPARISON_MODE
        )
        if comparison_mode == COMPARISON_MODE_ENABLED:
            shadow = self._read_shadow_prices()
            data.general_price_shadow = shadow["general_price_shadow"]
            data.feed_in_price_shadow = shadow["feed_in_price_shadow"]
            data.general_forecast_shadow = shadow["general_forecast_shadow"]
            data.feed_in_forecast_shadow = shadow["feed_in_forecast_shadow"]

            # Calculate price delta
            data.price_delta = abs(data.general_price - data.general_price_shadow)
            _LOGGER.debug(
                "Shadow prices: general=$%.3f/kWh, feed_in=$%.3f/kWh, delta=$%.3f/kWh",
                data.general_price_shadow,
                data.feed_in_price_shadow,
                data.price_delta,
            )
        else:
            data.general_price_shadow = 0.0
            data.feed_in_price_shadow = 0.0
            data.general_forecast_shadow = []
            data.feed_in_forecast_shadow = []
            data.comparison_match = True
            data.price_delta = 0.0

        # Issue #300: Read demand window from Amber Express
        # Derive from user's configured price spike entity (replace _price_spike with _demand_window)
        if pricing_source == PRICING_SOURCE_AMBER_EXPRESS:
            price_spike_entity = self.entry.data.get(CONF_PRICING_PRICE_SPIKE, "")
            if price_spike_entity:
                # Replace "price_spike" with "demand_window" to get the entity
                demand_window_entity = price_spike_entity.replace(
                    "price_spike", "demand_window"
                )
                data.demand_window_amber = self._read_bool(demand_window_entity)
                _LOGGER.debug(
                    "Reading Amber Express demand window from: %s",
                    demand_window_entity,
                )
            else:
                data.demand_window_amber = False
        else:
            data.demand_window_amber = False

        # Solcast
        today_entity = self._get_entity_id(CONF_SOLCAST_FORECAST_TODAY)
        tomorrow_entity = self._get_entity_id(CONF_SOLCAST_FORECAST_TOMORROW)

        data.solcast_today = self._read_solcast_forecast_list(today_entity)
        data.solcast_tomorrow = self._read_solcast_forecast_list(tomorrow_entity)

        _LOGGER.debug(
            "Solcast ingest: today_entity=%s (%s entries), tomorrow_entity=%s (%s entries)",
            today_entity,
            len(data.solcast_today),
            tomorrow_entity,
            len(data.solcast_tomorrow),
        )

        # Extract Solcast v4.5.1 analysis attributes (Issue #778)
        self._read_solcast_analysis(data, today_entity, tomorrow_entity)

        # Weather
        self._read_weather_state(data)

    def _read_weather_state(self, data: CoordinatorData) -> None:
        """Read weather entity current state (temperature and condition).

        Populates weather-related fields in CoordinatorData for use by
        the weather correlation system.

        NOTE: Temperature forecast is fetched asynchronously via the coordinator's
        _refresh_weather_forecast() method, which uses the modern weather.get_forecasts
        service (HA 2024.3+). The forecast attribute on weather entities was deprecated
        and removed in HA 2024.3+.

        Args:
            data: CoordinatorData instance to populate with weather data.

        """
        # Get weather entity from options (preferred) or data (fallback)
        weather_entity = self.entry.options.get(
            CONF_WEATHER_ENTITY
        ) or self.entry.data.get(CONF_WEATHER_ENTITY)

        if not weather_entity:
            _LOGGER.debug("No weather entity configured")
            data.weather_entity_id = ""
            return

        data.weather_entity_id = weather_entity

        state = self.hass.states.get(weather_entity)
        if state is None or state.state in ("unknown", "unavailable"):
            # #1310: a kept reading would be learned from as current. 0.0 is the
            # "no temperature" value that learning skips.
            data.weather_temperature_current = 0.0
            # Not "unknown": that bias bucket also holds real conditions.
            data.weather_condition = "unavailable"
            if state is None:
                _LOGGER.warning("Weather entity %s not found", weather_entity)
            else:
                _LOGGER.debug("Weather entity %s is %s", weather_entity, state.state)
            return

        # Read current temperature
        try:
            data.weather_temperature_current = float(
                state.attributes.get("temperature", 0)
            )
        except (ValueError, TypeError):
            data.weather_temperature_current = 0.0

        # Read current condition
        data.weather_condition = state.state

        # NOTE: Temperature forecast is no longer read from the deprecated 'forecast' attribute.
        # It's now fetched asynchronously via weather.get_forecasts service in the coordinator's
        # _refresh_weather_forecast() method, which populates data.weather_temperature_forecast.
        # The legacy 'forecast' attribute was removed in Home Assistant 2024.3+.

        _LOGGER.debug(
            "Weather state read: entity=%s, temp=%.1f°C, condition=%s",
            weather_entity,
            data.weather_temperature_current,
            data.weather_condition,
        )

    def check_automation_ready(
        self, data: CoordinatorData, suppress_warning: bool = False
    ) -> tuple[bool, dict[str, bool], list[str]]:
        """Check if all required inputs are valid for automation decisions.

        This validates that the system has all necessary data before making
        mode transition decisions. At startup, entities may not be fully
        populated, leading to incorrect mode inference.

        Issue #349: Prevents boost_charging inference from stale hardware state.
        Issue #551: Added suppress_warning to reduce log noise during startup.

        Args:
            data: CoordinatorData with current state values.
            suppress_warning: If True, log at DEBUG instead of WARNING level.

        Returns:
            Tuple of (is_ready, status_dict, missing_list):
            - is_ready: True if all required inputs are valid
            - status_dict: Dict of input_name -> is_valid
            - missing_list: List of missing/invalid input names

        """
        status: dict[str, bool] = {}
        missing: list[str] = []

        # 1. SOC must be read. Issue #987: 0% is a real (empty) battery; only
        # an unavailable entity counts as missing.
        # #1276: a SOC the integration stopped reporting keeps its last value, so
        # presence alone does not make it usable. Reuses this gate so the
        # fallback and recovery debounce apply.
        soc_stale = _entity_health_status(data, CONF_TESLEMETRY_SOC) == "stale"
        soc_valid = data.soc is not None and data.soc_available and not soc_stale
        status["soc"] = soc_valid
        if not soc_valid:
            missing.append(
                "SOC (stale: not reported recently)"
                if soc_stale
                else f"SOC (current: {data.soc})"
            )

        # 2. Prices must be available (Issue #330 already tracks this)
        # This checks if price entities are not unavailable
        prices_valid = data.prices_available
        status["prices_available"] = prices_valid
        if not prices_valid:
            stale = data.price_stale_reason
            missing.append(
                f"Price feed stale: {stale}" if stale else "Price entities unavailable"
            )

        # 3. Operation mode must be populated (not empty string)
        # Empty string indicates Teslemetry hasn't provided data yet
        operation_mode_valid = bool(
            data.operation_mode
        ) and data.operation_mode not in ("unknown", "unavailable")
        status["operation_mode"] = operation_mode_valid
        if not operation_mode_valid:
            missing.append(f"Operation mode (current: '{data.operation_mode}')")

        # 4. Backup reserve must be valid (>= 0)
        # Negative or None indicates data not yet populated
        backup_reserve_valid = (
            data.backup_reserve is not None and data.backup_reserve >= 0
        )
        status["backup_reserve"] = backup_reserve_valid
        if not backup_reserve_valid:
            missing.append(f"Backup reserve (current: {data.backup_reserve})")

        # 5. Solcast forecast should be ready (Issue #319 already tracks this)
        # We allow partial forecasts but not stale/unavailable
        forecast_valid = data.forecast_ready or data.forecast_status == "partial"
        status["forecast"] = forecast_valid
        if not forecast_valid:
            missing.append(f"Solcast forecast (status: {data.forecast_status})")

        # Overall ready state: all required inputs must be valid
        is_ready = all(status.values())

        # Issue #1228: this now runs on every evaluation, so only a change of
        # state is worth INFO.
        was_ready = data.automation_ready

        # Update CoordinatorData with results
        data.automation_ready = is_ready
        data.automation_ready_status = status
        data.automation_ready_missing = missing

        if not is_ready:
            log_level = logging.DEBUG if suppress_warning else logging.WARNING
            _LOGGER.log(
                log_level,
                "Automation not ready - missing inputs: %s",
                ", ".join(missing) if missing else "none",
            )
        else:
            _LOGGER.log(
                logging.DEBUG if was_ready else logging.INFO,
                "Automation ready - all required inputs valid",
            )

        return is_ready, status, missing
