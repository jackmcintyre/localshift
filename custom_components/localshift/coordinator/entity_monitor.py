"""Entity monitoring and health checks for LocalShift coordinator.

Responsibilities:
- Read external entity states
- Entity health checks (availability, staleness)
- Track broken/recovered entities
- Reset tracking on config changes
- Weather forecast refresh
- Tesla tariff refresh (when export can physically happen)
"""

from __future__ import annotations

import logging
from datetime import time, timedelta
from typing import TYPE_CHECKING

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_SELL_TARIFF,
    CONF_TESLEMETRY_SOC,
    CONF_TESLEMETRY_SOLAR_POWER,
    CONF_WEATHER_ENTITY,
    DEFAULT_PRICING_DATA_SOURCE,
    DOMAIN,
    PRICING_SOURCE_AMBER_EXPRESS,
    TESLA_TARIFF_LOOKAHEAD_HOURS,
)
from ..utils.entity_configs import unreporting_battery_inputs
from ..utils.export_availability import export_blocked_periods

if TYPE_CHECKING:  # pragma: no cover
    from .coordinator import LocalShiftCoordinator

_LOGGER = logging.getLogger(__name__)

# Repair issue raised while the battery inputs are stale, unavailable or missing
# (#1347, #1353).
STALE_INPUTS_ISSUE_ID = "battery_inputs_stale"
_STALE_INPUT_LABELS = {
    CONF_TESLEMETRY_SOC: "battery state of charge",
    CONF_TESLEMETRY_BATTERY_POWER: "battery power",
    CONF_TESLEMETRY_SOLAR_POWER: "solar power",
}


class EntityMonitor:
    """Monitors external entities and performs health checks."""

    def __init__(
        self,
        coordinator: LocalShiftCoordinator,
    ) -> None:
        """Initialize entity monitor.

        Args:
            coordinator: Parent coordinator instance
        """
        self._coordinator = coordinator
        # Issue #1097: warn once per failure streak, not on every 5-minute tick.
        self._tesla_tariff_read_failing = False
        # Issue #995: the synthetic-slot warning this monitor last appended, so
        # it can be withdrawn before the next one is added.
        self._synthetic_slot_warning: str | None = None
        # #1347: the stale inputs the repair issue currently names, or None
        # while no issue is raised. Compared each check so a steady state
        # touches the registry once, not every tick.
        self._stale_inputs_raised: tuple[str, ...] | None = None
        # An issue raised by an earlier instance (reload, crash) is not ours to
        # remember, so the first sync after start always reconciles it.
        self._repair_reconciled = False

    def read_all_external_state(self) -> None:
        """Read current state of all monitored external entities."""
        if self._coordinator._state_reader is None:
            return
        self._coordinator._state_reader.read_all_external_state(self._coordinator.data)

    def check_entity_health(self) -> None:
        """Check health of all tracked entities and update data.

        Populates integration status, errors, and warnings in CoordinatorData
        for sensors to expose to users.
        """
        self._check_validator_health()
        # Issue #956: independent of the validator being present -- a
        # sustained synthetic slot 0 must still escalate integration_status
        # even on a config with no entity_validator wired up.
        self._apply_synthetic_slot_health()

    def _check_validator_health(self) -> None:
        """Run the entity validator and copy its results onto CoordinatorData."""
        if self._coordinator._entity_validator is None:
            return

        # Check all entities (external dependencies)
        self._coordinator._entity_validator.check_all_entities()

        # Update coordinator data with health status
        data = self._coordinator.data
        validator = self._coordinator._entity_validator

        data.integration_status = validator.status.value
        data.integration_status_message = validator.get_user_friendly_message()
        data.entity_errors = validator.errors
        data.entity_warnings = validator.warnings
        data.required_entities_healthy = all(
            validator.get_required_entities_status().values()
        )

        # Get detailed health summary
        health_summary = validator.get_health_summary()
        data.entity_health = health_summary.get("entities", {})
        data.last_entity_check = health_summary.get("last_check", "")

        self._sync_stale_inputs_repair(data.entity_health)

        # Check LocalShift internal entities
        data.localshift_entity_health = validator.check_all_localshift_entities()

        # Detect orphaned registry entries owned by this config entry (Issue #880)
        config_entry_id = self._coordinator.entry.entry_id
        data.orphaned_localshift_entities = validator.check_orphaned_owned_entities(
            config_entry_id
        )
        if data.orphaned_localshift_entities:
            orphan_ids = ", ".join(sorted(data.orphaned_localshift_entities))
            count = len(data.orphaned_localshift_entities)
            orphan_warning = (
                f"{count} orphaned localshift "
                f"{'entity' if count == 1 else 'entities'}: {orphan_ids}"
            )
            data.entity_warnings = list(data.entity_warnings) + [orphan_warning]

        # Log any new errors
        if data.entity_errors:
            for error in data.entity_errors:
                _LOGGER.warning("Entity health error: %s", error)

        # Log warnings at debug level
        if data.entity_warnings:
            for warning in data.entity_warnings:
                _LOGGER.debug("Entity health warning: %s", warning)

    def _sync_stale_inputs_repair(self, entity_health: dict[str, object]) -> None:
        """Raise a repair issue while battery inputs are not reporting, delete it when they clear.

        #1347: a stopped Teslemetry integration leaves the plan resting on frozen
        values; #1353: an unloaded one leaves the entities unavailable or missing.
        The summary says so for stale (#1276); this tells the owner. Not raised
        during the startup grace period, when inputs have not reported yet.
        """
        stale = tuple(unreporting_battery_inputs(entity_health))
        if stale and self._coordinator._is_in_startup_grace():
            return
        if self._repair_reconciled and stale == (self._stale_inputs_raised or ()):
            return
        hass = self._coordinator.hass
        self._repair_reconciled = True
        if not stale:
            # A no-op when nothing is raised.
            ir.async_delete_issue(hass, DOMAIN, STALE_INPUTS_ISSUE_ID)
            self._stale_inputs_raised = None
            return
        ir.async_create_issue(
            hass,
            DOMAIN,
            STALE_INPUTS_ISSUE_ID,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=STALE_INPUTS_ISSUE_ID,
            translation_placeholders={
                "inputs": ", ".join(_STALE_INPUT_LABELS[key] for key in stale)
            },
        )
        self._stale_inputs_raised = stale

    def clear_stale_inputs_repair(self) -> None:
        """Delete the repair issue on unload, so it cannot outlive the integration."""
        ir.async_delete_issue(self._coordinator.hass, DOMAIN, STALE_INPUTS_ISSUE_ID)
        self._stale_inputs_raised = None

    def _apply_synthetic_slot_health(self) -> None:
        """Escalate a sustained synthetic-slot-0 rate into integration_status.

        Issue #956: ``engine/optimizer_facade.py`` records one sample per
        evaluation onto ``data.synthetic_slot_health``. This method reads
        that tracker's state and (a) fires a one-shot startup WARNING if the
        configured forecast source has never produced an entry covering
        "now", and (b) escalates ``integration_status`` to "degraded" (never
        downgrading "error") while the rate stays sustained above threshold.
        Clearing is automatic: once the tracker's own hysteresis flips
        `degraded` back to False, this method simply stops touching status,
        and `_check_validator_health` has already recomputed it from scratch
        this cycle.
        """
        data = self._coordinator.data
        # Issue #997: read the tracker directly. CoordinatorData always carries
        # one; a type check here could only ever skip the escalation silently.
        health = data.synthetic_slot_health

        # Issue #995: withdraw last cycle's warning before deciding on this
        # cycle's. With a validator the list was rebuilt above and this is a
        # no-op; without one nothing else clears it, and the warning would
        # otherwise be appended again on every check.
        if self._synthetic_slot_warning is not None:
            data.entity_warnings = [
                w for w in data.entity_warnings if w != self._synthetic_slot_warning
            ]
            self._synthetic_slot_warning = None

        # Issue #956 review fix: the pricing entity mappings live in
        # entry.data, never entry.options (get_option reads entry.options
        # and would always return None here) -- get_entity_id is the
        # accessor every other read site in the codebase uses
        # (coordinator.py:338, state/reader.py:497), and it falls back to
        # DEFAULT_ENTITY_IDS when the key is unset.
        forecast_entity = self._forecast_source_label()

        if health.needs_startup_warning:
            _LOGGER.warning(
                "SYNTHETIC_SLOT_STARTUP: no entry from the configured price "
                "forecast source %s has covered 'now' in %d evaluations "
                "since startup -- every slot 0 was either priced synthetically "
                "or not built at all (Issue #956)",
                forecast_entity,
                health.evaluations_since_start,
            )
            health.startup_warning_logged = True

        if not health.degraded:
            return

        # Issue #998: a sample is also counted when no slots were built at all
        # (empty forecast), so the wording names what is true of every counted
        # sample -- no forecast entry covered "now" -- not the synthetic
        # pricing step, which does not run on an empty build.
        warning = (
            f"no price forecast entry covered the current interval in "
            f"{round(health.rate * 100)}% of the last hour's evaluations "
            f"({health.sample_count} samples) -- check {forecast_entity}"
        )
        data.entity_warnings = list(data.entity_warnings) + [warning]
        self._synthetic_slot_warning = warning
        if data.integration_status == "ok":
            data.integration_status = "degraded"
            data.integration_status_message = warning

    def _forecast_source_label(self) -> str:
        """Name where the price forecast is read from, for warnings.

        Issue #1210: under Amber Express the forecast is the price entity's
        ``detailedForecast`` attribute; the forecast mapping is never read.
        """
        pricing_source = self._coordinator.entry.data.get(
            CONF_PRICING_DATA_SOURCE, DEFAULT_PRICING_DATA_SOURCE
        )
        if pricing_source == PRICING_SOURCE_AMBER_EXPRESS:
            price_entity = self._coordinator.get_entity_id(CONF_PRICING_GENERAL_PRICE)
            return f"the detailedForecast attribute of {price_entity}"
        return self._coordinator.get_entity_id(CONF_PRICING_GENERAL_FORECAST)

    def reset_entity_tracking_on_options_change(self) -> None:
        """Reset entity tracking when options change.

        Called when user reconfigures integration via options flow.
        Resets tracking for entities that may have changed (e.g., weather_entity)
        to clear broken status and allow recovery without restart.
        """
        if self._coordinator._entity_validator is None:
            return

        # Reset tracking for weather entity (most commonly reconfigured optional entity)
        self._coordinator._entity_validator.reset_entity_tracking(CONF_WEATHER_ENTITY)

        _LOGGER.info("Reset entity tracking for options change")

    async def refresh_weather_forecast(self) -> None:
        """Refresh temperature forecast from weather entity.

        Uses the modern weather.get_forecasts service (HA 2024.3+) with caching.
        Updates CoordinatorData with the latest forecast for use by sensors.
        """
        if self._coordinator._computation_engine is None:
            _LOGGER.debug(
                "Computation engine not initialized, skipping weather forecast"
            )
            return

        forecasts = (
            await self._coordinator._computation_engine.async_refresh_weather_forecast()
        )

        if forecasts is not None:
            # Update CoordinatorData with the forecast data
            self._coordinator.data.weather_temperature_forecast = {}
            for forecast in forecasts:
                hour = forecast.slot_time.hour
                temperature = forecast.temperature
                if temperature is not None:
                    self._coordinator.data.weather_temperature_forecast[hour] = (
                        temperature
                    )

            _LOGGER.debug(
                "Updated weather forecast: %d hours of temperature data",
                len(self._coordinator.data.weather_temperature_forecast),
            )

    async def refresh_tesla_tariff(self, *, at_startup: bool = False) -> None:
        """Refresh the periods in which Tesla's tariff will not export (#1097).

        Reads the sell-tariff calendar and stores the below-top-rate periods on
        CoordinatorData for the planner and state machine. Whenever the tariff
        cannot be read the previous periods are kept: they are absolute times,
        so a stale set ages out on its own rather than blocking the wrong hours.
        Never raises — this runs in the startup path.

        ``at_startup``: the calendar is routinely not loaded yet when the
        integration starts (#1143), so that failure logs at INFO and does not
        count as the start of a failure streak. The first medium-tick read
        still warns if the calendar is still unreadable then.
        """
        entity_id = self._coordinator.get_entity_id(CONF_TESLEMETRY_SELL_TARIFF)
        if not entity_id:
            return

        now = dt_util.now()
        try:
            response = await self._coordinator.hass.services.async_call(
                "calendar",
                "get_events",
                {
                    "entity_id": entity_id,
                    "start_date_time": now.isoformat(),
                    "end_date_time": (
                        now + timedelta(hours=TESLA_TARIFF_LOOKAHEAD_HOURS)
                    ).isoformat(),
                },
                blocking=True,
                return_response=True,
            )
        except Exception as err:
            if at_startup:
                _LOGGER.info(
                    "Tesla tariff calendar %s not readable at start-up, "
                    "retrying on the next medium tick: %s",
                    entity_id,
                    err,
                )
                return
            if not self._tesla_tariff_read_failing:
                _LOGGER.warning(
                    "Cannot read Tesla tariff from %s, keeping the last known "
                    "export periods: %s",
                    entity_id,
                    err,
                )
            self._tesla_tariff_read_failing = True
            return
        self._tesla_tariff_read_failing = False

        calendar = response.get(entity_id) if isinstance(response, dict) else None
        events = calendar.get("events") if isinstance(calendar, dict) else None
        if not isinstance(events, list) or not events:
            _LOGGER.debug("No Tesla tariff events returned by %s", entity_id)
            return

        periods = export_blocked_periods(events)
        if periods != self._coordinator.data.export_blocked_periods:
            _LOGGER.info(
                "Tesla tariff: export unavailable in %d period(s) over the next %dh: %s",
                len(periods),
                TESLA_TARIFF_LOOKAHEAD_HOURS,
                ", ".join(
                    f"{start.isoformat()} to {end.isoformat()}"
                    for start, end in periods
                )
                or "none",
            )
        self._coordinator.data.export_blocked_periods = periods

    def parse_time_option(self, key: str, default: str) -> time:
        """Parse a time string option (HH:MM:SS) into a time object.

        Args:
            key: Config option key
            default: Default time string if option not set

        Returns:
            Parsed time object
        """
        time_str = str(self._coordinator.get_option(key, default))
        parts = time_str.split(":")
        try:
            return time(
                int(parts[0]),
                int(parts[1]) if len(parts) > 1 else 0,
                int(parts[2]) if len(parts) > 2 else 0,
            )
        except (ValueError, IndexError):
            _LOGGER.debug(
                "Invalid time format for %s: %s. Using default: %s",
                key,
                time_str,
                default,
            )
            d_parts = default.split(":")
            return time(int(d_parts[0]), int(d_parts[1]), int(d_parts[2]))
