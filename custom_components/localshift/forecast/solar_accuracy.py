"""Solar forecast accuracy tracking and bias correction.

Issue #378: Tracks forecast vs actual solar production to detect and correct
systematic bias in Solcast forecasts. Learns context-specific bias patterns
based on time of day, weather condition, and season.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

MAX_PERIOD_RECORDS = 1440
# What the stored forecasts are graded against (Issue #1299): Solcast's median.
FORECAST_BASIS = "solcast_median"
# Confidence ceiling while the tracker has too few samples to grade Solcast
# (after the #1299 reset, and on a fresh install): the raw median runs about
# 1.15x actual in summer, which under-charges going into the demand window, so
# stay conservative. Close to the ~0.74 a typical energy-weighted accuracy gives.
DORMANT_CONFIDENCE_CEILING = 0.7
BIAS_HALF_LIFE_DAYS = 7.0
MIN_SOLAR_CORRECTION_SAMPLES = 20

# Over-forecast cap (issue #916): learned day-level over-forecast ratio drives
# the median→P10 confidence blend.
OVERFORECAST_HALF_LIFE_DAYS = 2.0
OVERFORECAST_LOOKBACK_DAYS = 7.0
OVERFORECAST_MIN_DAY_FORECAST_KWH = 2.0
OVERFORECAST_MIN_COMPLETED_DAYS = 2
OVERFORECAST_MIN_SPREAD = 0.05


def _period_key(period_start: datetime) -> str:
    """Derive the pending-forecast dict key for a 30-min period.

    Normalizes to UTC *before* flooring to the :00/:30 boundary (second/
    microsecond zeroed) so both sides of the record/backfill handshake agree
    regardless of caller timezone or timestamp quirks.

    Two failure modes this guards against (#881):

    1. Timezone asymmetry. The record side (optimizer_facade) parses Amber slot
       timestamps in their UTC offset ('2026-06-13T03:00:00+00:00'), while the
       backfill side (tick_scheduler) keys off a LOCAL-time tick
       ('2026-06-13T13:00:00+10:00'). The SAME instant serialized to two
       different isoformat strings, so the dict lookup always missed (0 samples
       even with 80+ pending). Casting both to UTC first makes the key the
       canonical instant.
    2. Sub-minute offset. Live Amber slot timestamps carry a +1-second offset
       (18:00:01) while the actuals integration floors to the exact boundary
       (18:00:00). Flooring second/microsecond reconciles those.

    Naive datetimes (no tzinfo) are assumed to already be UTC.
    """
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=UTC)
    period_start = period_start.astimezone(UTC)
    return period_start.replace(
        minute=(period_start.minute // 30) * 30, second=0, microsecond=0
    ).isoformat()


@dataclass
class SolarPeriodRecord:
    """Record of forecast vs actual for a 30-min period.

    Attributes:
        period_start: Start time of the 30-min period
        forecast_kwh: Solar forecast from Solcast pv_estimate
        actual_kwh: Actual solar energy produced
        weather_condition: Weather during period (sunny, cloudy, rainy, etc.)
        time_of_day: Time bucket (morning, afternoon, evening)
        season: Season (summer, autumn, winter, spring)
        bias: Calculated bias (forecast - actual) / forecast, or 0 if no forecast

    """

    period_start: datetime
    forecast_kwh: float
    actual_kwh: float
    weather_condition: str
    time_of_day: str
    season: str
    bias: float = 0.0
    additive_bias: float = 0.0
    is_boost_period: bool = False
    forecast_p10_kwh: float = 0.0

    def __post_init__(self) -> None:
        """Calculate bias after initialization."""
        self.additive_bias = self.forecast_kwh - self.actual_kwh
        if self.forecast_kwh > 0.01:
            self.bias = (self.forecast_kwh - self.actual_kwh) / self.forecast_kwh
        else:
            self.bias = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to a dictionary for storage.

        Returns:
            Dictionary with all record fields serialized.

        """
        return {
            "period_start": self.period_start.isoformat(),
            "forecast_kwh": self.forecast_kwh,
            "actual_kwh": self.actual_kwh,
            "weather_condition": self.weather_condition,
            "time_of_day": self.time_of_day,
            "season": self.season,
            "bias": self.bias,
            "additive_bias": self.additive_bias,
            "is_boost_period": self.is_boost_period,
            "forecast_p10_kwh": self.forecast_p10_kwh,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SolarPeriodRecord:
        """Deserialize a record from a dictionary.

        Args:
            data: Dictionary with serialized record data.

        Returns:
            SolarPeriodRecord instance.

        """
        period_start = datetime.fromisoformat(data["period_start"])
        return cls(
            period_start=period_start,
            forecast_kwh=data.get("forecast_kwh", 0.0),
            actual_kwh=data.get("actual_kwh", 0.0),
            weather_condition=data.get("weather_condition", "unknown"),
            time_of_day=data.get("time_of_day", "unknown"),
            season=data.get("season", "unknown"),
            bias=data.get("bias", 0.0),
            additive_bias=data.get("additive_bias", 0.0),
            is_boost_period=data.get("is_boost_period", False),
            forecast_p10_kwh=data.get("forecast_p10_kwh", 0.0),
        )


@dataclass
class SolarBiasMetrics:
    """Aggregated solar forecast bias metrics.

    Attributes:
        overall_bias: Mean bias across all samples
        bias_by_time: Bias grouped by time of day
        bias_by_weather: Bias grouped by weather condition
        bias_by_season: Bias grouped by season
        sample_count: Total number of samples
        mape: Mean Absolute Percentage Error
        accuracy: Overall accuracy percentage (100 - MAPE)

    """

    overall_bias: float = 0.0
    overall_additive_bias: float = 0.0
    bias_by_time: dict[str, float] = field(default_factory=dict)
    bias_by_weather: dict[str, float] = field(default_factory=dict)
    bias_by_season: dict[str, float] = field(default_factory=dict)
    additive_bias_by_time: dict[str, float] = field(default_factory=dict)
    additive_bias_by_weather: dict[str, float] = field(default_factory=dict)
    additive_bias_by_season: dict[str, float] = field(default_factory=dict)
    sample_count: int = 0
    mape: float = 0.0
    accuracy: float = 100.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the metrics to a dictionary for storage.

        Returns:
            Dictionary with all metric fields.

        """
        return {
            "overall_bias": self.overall_bias,
            "overall_additive_bias": self.overall_additive_bias,
            "bias_by_time": self.bias_by_time,
            "bias_by_weather": self.bias_by_weather,
            "bias_by_season": self.bias_by_season,
            "additive_bias_by_time": self.additive_bias_by_time,
            "additive_bias_by_weather": self.additive_bias_by_weather,
            "additive_bias_by_season": self.additive_bias_by_season,
            "sample_count": self.sample_count,
            "mape": self.mape,
            "accuracy": self.accuracy,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SolarBiasMetrics:
        """Deserialize metrics from a dictionary.

        Args:
            data: Dictionary with serialized metrics.

        Returns:
            SolarBiasMetrics instance.

        """
        return cls(
            overall_bias=data.get("overall_bias", 0.0),
            overall_additive_bias=data.get("overall_additive_bias", 0.0),
            bias_by_time=data.get("bias_by_time", {}),
            bias_by_weather=data.get("bias_by_weather", {}),
            bias_by_season=data.get("bias_by_season", {}),
            additive_bias_by_time=data.get("additive_bias_by_time", {}),
            additive_bias_by_weather=data.get("additive_bias_by_weather", {}),
            additive_bias_by_season=data.get("additive_bias_by_season", {}),
            sample_count=data.get("sample_count", 0),
            mape=data.get("mape", 0.0),
            accuracy=data.get("accuracy", 100.0),
        )


class SolarAccuracyTracker:
    """Tracks solar forecast accuracy and provides bias metrics.

    Flow:
    1. record_forecast(): Store forecast when period starts (called from slot_builder)
    2. backfill_actual(): Compare when period ends, calculate bias (called from coordinator)

    Uses time-weighted average with exponential decay to favor recent data.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the solar accuracy tracker.

        Args:
            hass: Home Assistant instance.
            entry_id: Config entry ID for storage key.

        """
        self._hass = hass
        self._store = Store(
            hass, version=1, key=f"localshift.solar_accuracy.{entry_id}"
        )
        self._pending_forecasts: dict[str, SolarPeriodRecord] = {}
        self._period_records: deque[SolarPeriodRecord] = deque(
            maxlen=MAX_PERIOD_RECORDS
        )
        self._metrics = SolarBiasMetrics()
        self._save_pending = False

    @property
    def metrics(self) -> SolarBiasMetrics:
        return self._metrics

    async def async_load(self) -> None:
        """Load stored data from HA storage."""
        try:
            data = await self._store.async_load()
            if data is None:
                _LOGGER.debug("No stored solar accuracy data found")
                return

            # Issue #1299: records written before this marker graded the
            # confidence-blended forecast, so they under-grade Solcast and
            # would hold the ceiling low for ~60 days (the record window).
            # Start the history again rather than carry mis-graded samples.
            if data.get("forecast_basis") != FORECAST_BASIS:
                _LOGGER.info(
                    "Discarding solar accuracy history graded on the blended forecast (#1299)"
                )
                return

            records_data = data.get("period_records", [])
            for record_data in records_data:
                try:
                    record = SolarPeriodRecord.from_dict(record_data)
                    self._period_records.append(record)
                except Exception as err:
                    _LOGGER.warning("Failed to load solar period record: %s", err)

            # Restore in-flight pending forecasts (#881): a mid-day restart must
            # not silently drop periods whose forecast was recorded but whose
            # actual had not yet been backfilled. Re-key through _period_key so a
            # tz-format change can never strand a restored pending.
            pending_data = data.get("pending_forecasts", [])
            for record_data in pending_data:
                try:
                    record = SolarPeriodRecord.from_dict(record_data)
                    self._pending_forecasts[_period_key(record.period_start)] = record
                except Exception as err:
                    _LOGGER.warning("Failed to load pending solar forecast: %s", err)
            # Drop any pending that is already too old to ever receive an actual.
            self.evict_stale_pendings()

            if self._period_records:
                self._recompute_metrics()
            elif "metrics" in data:
                self._metrics = SolarBiasMetrics.from_dict(data["metrics"])

            _LOGGER.info(
                "Loaded solar accuracy data: %d records, %d pending, bias=%.2f, samples=%d",
                len(self._period_records),
                len(self._pending_forecasts),
                self._metrics.overall_bias,
                self._metrics.sample_count,
            )
        except Exception as err:
            _LOGGER.warning("Failed to load solar accuracy data: %s", err)

    async def async_save(self) -> None:
        """Save data to HA storage."""
        if not self._save_pending:
            return

        try:
            data = {
                "forecast_basis": FORECAST_BASIS,
                "period_records": [r.to_dict() for r in self._period_records],
                "pending_forecasts": [
                    r.to_dict() for r in self._pending_forecasts.values()
                ],
                "metrics": self._metrics.to_dict(),
            }
            await self._store.async_save(data)
            self._save_pending = False
            _LOGGER.debug("Saved solar accuracy data")
        except Exception as err:
            _LOGGER.warning("Failed to save solar accuracy data: %s", err)

    def record_forecast(
        self,
        period_start: datetime,
        forecast_kwh: float,
        weather_condition: str,
        is_boost: bool = False,
        forecast_p10_kwh: float = 0.0,
    ) -> None:
        """Record a solar forecast for a 30-min period.

        Called when building slots - stores forecast for later comparison.
        Keyed by the floored 30-min boundary (see _period_key).
        """
        key = _period_key(period_start)
        time_of_day = self._get_time_of_day(period_start)
        season = self._get_season(period_start)

        record = SolarPeriodRecord(
            period_start=period_start,
            forecast_kwh=forecast_kwh,
            actual_kwh=0.0,
            weather_condition=self._normalize_weather(weather_condition),
            time_of_day=time_of_day,
            season=season,
            is_boost_period=is_boost,
            forecast_p10_kwh=forecast_p10_kwh,
        )
        self._pending_forecasts[key] = record
        self._save_pending = True
        _LOGGER.debug(
            "Recorded solar forecast for %s: %.3f kWh, weather=%s, time=%s, season=%s",
            period_start.strftime("%H:%M"),
            forecast_kwh,
            weather_condition,
            time_of_day,
            season,
        )

    def backfill_actual(
        self,
        period_start: datetime,
        actual_kwh: float,
        is_boost: bool | None = None,
    ) -> None:
        """Backfill actual solar energy for a completed period.

        Called by coordinator after a period ends. Calculates bias and stores
        the completed record.

        Args:
            period_start: Start of the completed 30-min period.
            actual_kwh: Measured solar energy for the period.
            is_boost: Override the pending's boost flag at flush time. The boost
                state recorded when the forecast was made may differ from the
                state during the period itself. ``None`` (default) preserves the
                pending's existing flag — backward compatible with old callers.
        """
        key = _period_key(period_start)
        pending = self._pending_forecasts.pop(key, None)

        if pending is None:
            _LOGGER.debug(
                "No pending forecast for period %s, skipping backfill",
                period_start.strftime("%H:%M"),
            )
            return

        # Drop information-free overnight samples (zero forecast AND zero actual)
        # so they don't inflate sample_count toward the 20-sample threshold.
        # Dusk periods (forecast > 0, tiny actual) are kept — that bias matters.
        if pending.forecast_kwh <= 0.01 and actual_kwh <= 0.01:
            return

        if is_boost is not None:
            pending.is_boost_period = is_boost

        pending.actual_kwh = actual_kwh
        pending.__post_init__()

        self._period_records.append(pending)
        self._save_pending = True

        self._recompute_metrics()

        _LOGGER.info(
            "Solar period %s: forecast=%.3f kWh, actual=%.3f kWh, bias=%.1f%%%s",
            period_start.strftime("%H:%M"),
            pending.forecast_kwh,
            actual_kwh,
            pending.bias * 100,
            " (boost, excluded from metrics)" if pending.is_boost_period else "",
        )

    def evict_stale_pendings(self, max_age_hours: float = 4.0) -> None:
        """Drop past-dated pending forecasts that never received an actual.

        Safety net for periods that never got a backfill (e.g. a restart
        mid-period). Only past-dated entries are dropped; future horizon slots
        are legitimately pending.
        """
        from datetime import timedelta

        cutoff = dt_util.now() - timedelta(hours=max_age_hours)
        stale = [
            key
            for key, record in self._pending_forecasts.items()
            if record.period_start < cutoff
        ]
        for key in stale:
            del self._pending_forecasts[key]
        if stale:
            _LOGGER.debug("Evicted %d stale pending solar forecasts", len(stale))

    def _recompute_metrics(self) -> None:
        """Recompute aggregated metrics from all period records."""
        if not self._period_records:
            return

        records = [r for r in self._period_records if not r.is_boost_period]
        if not records:
            self._metrics = SolarBiasMetrics()
            return

        self._metrics.sample_count = len(records)
        self._metrics.overall_bias = sum(r.bias for r in records) / len(records)
        self._metrics.overall_additive_bias = sum(
            r.additive_bias for r in records
        ) / len(records)

        # Issue #1299: energy-weighted error, sum|f - a| / sum a. A per-period
        # percentage divides by each period's actual, so small dawn, dusk and
        # cloudy actuals dominate it (an unbiased median read 107% "MAPE").
        error_kwh = 0.0
        actual_kwh = 0.0
        for r in records:
            if r.actual_kwh > 0.01:
                error_kwh += abs(r.forecast_kwh - r.actual_kwh)
                actual_kwh += r.actual_kwh
        self._metrics.mape = 100 * error_kwh / actual_kwh if actual_kwh > 0 else 0.0
        self._metrics.accuracy = max(0.0, 100.0 - self._metrics.mape)

        by_time: dict[str, list[float]] = defaultdict(list)
        by_weather: dict[str, list[float]] = defaultdict(list)
        by_season: dict[str, list[float]] = defaultdict(list)
        additive_by_time: dict[str, list[float]] = defaultdict(list)
        additive_by_weather: dict[str, list[float]] = defaultdict(list)
        additive_by_season: dict[str, list[float]] = defaultdict(list)
        self._count_by_time: dict[str, int] = defaultdict(int)

        for r in records:
            by_time[r.time_of_day].append(r.bias)
            by_weather[r.weather_condition].append(r.bias)
            by_season[r.season].append(r.bias)
            additive_by_time[r.time_of_day].append(r.additive_bias)
            additive_by_weather[r.weather_condition].append(r.additive_bias)
            additive_by_season[r.season].append(r.additive_bias)
            self._count_by_time[r.time_of_day] += 1

        self._metrics.bias_by_time = {k: sum(v) / len(v) for k, v in by_time.items()}
        self._metrics.bias_by_weather = {
            k: sum(v) / len(v) for k, v in by_weather.items()
        }
        self._metrics.bias_by_season = {
            k: sum(v) / len(v) for k, v in by_season.items()
        }
        self._metrics.additive_bias_by_time = {
            k: sum(v) / len(v) for k, v in additive_by_time.items()
        }
        self._metrics.additive_bias_by_weather = {
            k: sum(v) / len(v) for k, v in additive_by_weather.items()
        }
        self._metrics.additive_bias_by_season = {
            k: sum(v) / len(v) for k, v in additive_by_season.items()
        }

    def _compute_context_metric(
        self,
        time_of_day: str | None,
        weather: str | None,
        season: str | None,
        metric_getter: Callable[[SolarPeriodRecord], float],
    ) -> tuple[float, int] | None:
        """Recency-weighted metric over the records matching a context.

        Passing ``None`` for time_of_day / weather / season widens that
        dimension to "any" — the mechanism _resolve_bias_scope() uses to fall
        back to a coarser bucket when the exact context is under-sampled.

        Boost periods are excluded, matching _recompute_metrics(): during a
        forced grid charge the measured "solar" figure is contaminated, so its
        bias is not a forecast error. Without this the gate (sample_count,
        boost-excluded) and the lookup disagreed about which records count.
        """
        now = dt_util.now()
        values: list[tuple[float, float]] = []

        for record in self._period_records:
            if record.is_boost_period:
                continue
            if time_of_day and record.time_of_day != time_of_day:
                continue
            if weather and record.weather_condition != weather:
                continue
            if season and record.season != season:
                continue

            age_days = (now - record.period_start).total_seconds() / 86400.0
            weight = math.exp(-(math.log(2) * age_days) / BIAS_HALF_LIFE_DAYS)
            values.append((metric_getter(record), weight))

        if not values:
            return None

        total_weight = sum(weight for _, weight in values)
        weighted_value = sum(value * weight for value, weight in values) / total_weight
        return (weighted_value, len(values))

    @staticmethod
    def _get_time_of_day(dt: datetime) -> str:
        """Classify time of day for bias grouping."""
        hour = dt.hour
        if 6 <= hour < 12:
            return "morning"
        elif 12 <= hour < 18:
            return "afternoon"
        elif 18 <= hour < 21:
            return "evening"
        else:
            return "night"

    @staticmethod
    def _get_season(dt: datetime) -> str:
        """Get season from date (Southern hemisphere convention)."""
        month = dt.month
        if month in (12, 1, 2):
            return "summer"
        elif month in (3, 4, 5):
            return "autumn"
        elif month in (6, 7, 8):
            return "winter"
        else:
            return "spring"

    @staticmethod
    def _normalize_weather(condition: str | None) -> str:
        """Normalize weather condition to standard groups."""
        if not condition:
            return "unknown"

        condition_lower = condition.lower()
        if condition_lower == "unavailable":
            return "unavailable"

        if "sunny" in condition_lower or "clear" in condition_lower:
            return "sunny"
        elif "cloudy" in condition_lower or "overcast" in condition_lower:
            return "cloudy"
        elif "rain" in condition_lower or "shower" in condition_lower:
            return "rainy"
        elif "snow" in condition_lower or "hail" in condition_lower:
            return "snow"
        elif "fog" in condition_lower or "mist" in condition_lower:
            return "foggy"
        else:
            return "unknown"

    def reported_accuracy(self) -> float | None:
        """Realized accuracy percentage, or None while under-sampled (#881).

        Returns None until MIN_SOLAR_CORRECTION_SAMPLES periods are recorded so
        the sensor reports 'insufficient data' rather than a fabricated perfect
        100% (the SolarBiasMetrics.accuracy default). Once enough samples exist
        it returns the measured accuracy.
        """
        if not self.has_sufficient_samples():
            return None
        return self._metrics.accuracy

    def has_sufficient_samples(self) -> bool:
        """Check if we have enough samples for bias correction.

        Returns:
            True if sample_count >= MIN_SOLAR_CORRECTION_SAMPLES.
        """
        return self._metrics.sample_count >= MIN_SOLAR_CORRECTION_SAMPLES

    def get_status_dict(self) -> dict[str, Any]:
        """Return metrics plus operational status for sensor observability.

        Surfaces how close the tracker is to activating bias correction
        (sample_count vs MIN_SOLAR_CORRECTION_SAMPLES) and how many pending /
        boost-excluded records there are — so progress is visible without
        log-diving.
        """
        status = self._metrics.to_dict()
        status.update({
            "pending_forecasts": len(self._pending_forecasts),
            "samples_until_active": max(
                0, MIN_SOLAR_CORRECTION_SAMPLES - self._metrics.sample_count
            ),
            "min_samples_required": MIN_SOLAR_CORRECTION_SAMPLES,
            "correction_active": self.has_sufficient_samples(),
            "correction_scope": self.active_correction_scope(),
            "boost_records_excluded": sum(
                1 for r in self._period_records if r.is_boost_period
            ),
        })
        return status

    def accuracy_confidence_ceiling(self, low: float = 0.3, high: float = 1.0) -> float:
        """Return a confidence ceiling derived from realized forecast accuracy.

        Returns DORMANT_CONFIDENCE_CEILING (capped at ``high``) while
        insufficient samples exist (until MIN_SOLAR_CORRECTION_SAMPLES = 20
        periods are recorded).
        Once active, maps accuracy% to a ceiling: <=50% → low, linear to 1.0 at >=85%.
        """
        if not self.has_sufficient_samples():
            return min(high, DORMANT_CONFIDENCE_CEILING)
        accuracy = self._metrics.accuracy  # 0-100 scale
        if accuracy <= 50.0:
            return low
        if accuracy >= 85.0:
            return high
        # Linear interpolation between (50, low) and (85, high)
        return low + (high - low) * (accuracy - 50.0) / 35.0

    def _aggregate_completed_days(self, today: date) -> dict[date, dict[str, float]]:
        """Group non-boost records into per-local-day forecast/actual/P10 totals.

        Only completed days (date < today) are returned; today's partial
        history must not feed the cap.
        """
        days: dict[date, dict[str, float]] = defaultdict(
            lambda: {"forecast": 0.0, "actual": 0.0, "p10": 0.0}
        )
        for record in self._period_records:
            if record.is_boost_period:
                continue
            day = record.period_start.date()
            if day >= today:
                continue
            totals = days[day]
            totals["forecast"] += record.forecast_kwh
            totals["actual"] += record.actual_kwh
            totals["p10"] += record.forecast_p10_kwh
        return days

    def overforecast_confidence_cap(self) -> float:
        """Confidence cap learned from recent whole-day over-forecast ratios.

        Issue #916: Solcast over-forecasts cloudy days (median high, P10
        closer to reality). This measures the energy-weighted actual/forecast
        ratio R over recent completed local days, plus the P10/forecast ratio
        P̄, and returns a confidence cap ``1 - w`` where
        ``w = clamp((1-R)/(1-P̄), 0, 1)``. Flowing ``1-w`` through the
        existing median→P10 blend lands the blended forecast at ~R of median
        on days whose spread matches the learned P̄ — while never scaling up
        and leaving narrow-spread (clear) days untouched.

        Guards (all return 1.0 — no correction): fewer than
        OVERFORECAST_MIN_COMPLETED_DAYS qualifying days, no P10 data, spread
        ``1-P̄`` below OVERFORECAST_MIN_SPREAD, or R ≥ 1.0 (no over-forecast).

        Returns:
            Confidence ceiling in [0, 1]; 1.0 means no correction.
        """
        now = dt_util.now()
        today = now.date()

        days = self._aggregate_completed_days(today)

        weighted_forecast = 0.0
        weighted_actual = 0.0
        weighted_p10 = 0.0
        qualifying_days = 0
        for day, totals in days.items():
            age_days = (today - day).days
            if age_days > OVERFORECAST_LOOKBACK_DAYS:
                continue
            if totals["forecast"] < OVERFORECAST_MIN_DAY_FORECAST_KWH:
                continue
            weight = 0.5 ** (age_days / OVERFORECAST_HALF_LIFE_DAYS)
            weighted_forecast += weight * totals["forecast"]
            weighted_actual += weight * totals["actual"]
            weighted_p10 += weight * totals["p10"]
            qualifying_days += 1

        if qualifying_days < OVERFORECAST_MIN_COMPLETED_DAYS:
            return 1.0
        if weighted_forecast <= 0.0 or weighted_p10 <= 0.0:
            return 1.0

        ratio = weighted_actual / weighted_forecast
        p10_ratio = weighted_p10 / weighted_forecast
        if ratio >= 1.0:
            return 1.0
        spread = 1.0 - p10_ratio
        if spread < OVERFORECAST_MIN_SPREAD:
            return 1.0

        w_blend = (1.0 - ratio) / spread
        w_blend = max(0.0, min(1.0, w_blend))
        cap = 1.0 - w_blend
        _LOGGER.debug(
            "Over-forecast cap: ratio=%.3f, p10_ratio=%.3f, cap=%.3f (%d days)",
            ratio,
            p10_ratio,
            cap,
            qualifying_days,
        )
        return cap

    def _resolve_bias_scope(
        self,
        time_of_day: str,
        weather: str,
        season: str | None,
    ) -> tuple[float, int, str] | None:
        """Find the narrowest context bucket that carries enough evidence.

        The bias signal is real but sparse. Requiring the exact
        (time_of_day, weather, season) triple to hold MIN_SOLAR_CORRECTION_SAMPLES
        records of its own meant the correction almost never applied: samples
        split across weather conditions, and every season boundary silently
        reset the season key and emptied every bucket. The sensor reported
        correction_active (a *global* sample count) while every lookup returned
        a 1.0 multiplier and the optimizer saw an uncorrected forecast.

        So walk specific -> coarse and take the first bucket with enough
        samples. Each rung is a superset of the one above it, so the result is
        "narrowest context still backed by evidence" rather than
        all-or-nothing. Recency weighting (BIAS_HALF_LIFE_DAYS) keeps a coarse
        bucket tracking present conditions instead of averaging a whole
        season flat.

        Returns (weighted_bias, sample_count, scope_label), or None when even
        the global bucket is under-sampled.
        """
        ladder: tuple[tuple[str, str | None, str | None, str | None], ...] = (
            ("time+weather+season", time_of_day, weather, season),
            ("time+weather", time_of_day, weather, None),
            ("time", time_of_day, None, None),
            ("global", None, None, None),
        )
        if weather == "unavailable":
            # #1310: no reading picks no weather bucket; use the overall rungs.
            ladder = ladder[2:]

        for label, tod, wx, szn in ladder:
            result = self._compute_context_metric(
                tod, wx, szn, lambda record: record.bias
            )
            if result is None:
                continue
            weighted_bias, sample_count = result
            if sample_count >= MIN_SOLAR_CORRECTION_SAMPLES:
                return (weighted_bias, sample_count, label)

        return None

    def active_correction_scope(self) -> str | None:
        """Which ladder rung the newest record's context currently resolves to.

        Surfaced on the sensor so "is the correction doing anything, and at
        what granularity" is answerable without log-diving — the question the
        old global-count-only correction_active flag could not answer.
        """
        for record in reversed(self._period_records):
            if record.is_boost_period:
                continue
            resolved = self._resolve_bias_scope(
                record.time_of_day, record.weather_condition, record.season
            )
            return None if resolved is None else resolved[2]
        return None

    def get_bias_correction(
        self,
        time_of_day: str,
        weather: str,
        season: str | None = None,
    ) -> float:
        """Get bias correction factor for given context.

        Returns a multiplier clamped to [0.5, 1.5].
        Returns 1.0 if insufficient samples (< MIN_SOLAR_CORRECTION_SAMPLES).
        A positive bias means forecasts overestimate, so we reduce solar_kwh.
        A negative bias means forecasts underestimate, so we increase solar_kwh.

        Args:
            time_of_day: Time bucket ('morning', 'afternoon', 'evening', 'night')
            weather: Weather condition ('sunny', 'cloudy', 'rainy', etc.)
            season: Season ('summer', 'autumn', 'winter', 'spring'), optional for coarser granularity

        Returns:
            Bias correction factor. Returns 1.0 if no historical data available
            or insufficient samples. Values < 1.0 reduce forecast (overestimate),
            > 1.0 increase (underestimate). Clamped to [0.5, 1.5].

        """
        normalized_weather = self._normalize_weather(weather)
        resolved = self._resolve_bias_scope(time_of_day, normalized_weather, season)
        if resolved is None:
            return 1.0

        weighted_bias, sample_count, scope = resolved

        _LOGGER.debug(
            "Bias correction for %s/%s/%s: bias=%.2f%%, samples=%d, scope=%s",
            time_of_day,
            normalized_weather,
            season or "any",
            weighted_bias * 100,
            sample_count,
            scope,
        )
        correction = 1.0 - weighted_bias
        return max(0.5, min(1.5, correction))

    def apply_bias_correction(
        self,
        forecast_kwh: float,
        time_of_day: str,
        weather: str,
        season: str | None = None,
    ) -> float:
        """Apply bias correction to a solar forecast.

        Uses multiplicative correction only (issue #760 removed additive).
        Returns 1.0 (no correction) if insufficient samples.

        Args:
            forecast_kwh: Raw forecast from Solcast
            time_of_day: Time bucket for context
            weather: Weather condition for context
            season: Season for context (optional)

        Returns:
            Corrected forecast kWh (minimum 0.0)
        """
        multiplier = self.get_bias_correction(time_of_day, weather, season)
        return max(0.0, forecast_kwh * multiplier)
