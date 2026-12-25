"""Coordinator for the LocalShift integration.

Subscribes to external entity state changes (Teslemetry, pricing, Solcast),
coordinates internal state updates, and triggers automation logic.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_BATTERY_TARGET,
    CONF_DEMAND_WINDOW_END,
    CONF_NOTIFY_SERVICE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    CONF_PRICING_PRICE_SPIKE,
    CONF_SOLCAST_FORECAST_TODAY,
    CONF_SOLCAST_FORECAST_TOMORROW,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_LOAD_POWER,
    CONF_WEATHER_ENTITY,
    DEFAULT_BATTERY_TARGET,
    DEFAULT_DEMAND_WINDOW_END,
    SWITCH_DEFAULTS,
    SWITCH_STATE_PREFIX,
    BatteryMode,
)
from ..forecast.bootstrapper import ForecastBootstrapper
from ..learning.telemetry import DecisionTelemetry
from ..services.evaluation_dispatcher import EvaluationDispatcher
from ..services.subscription_manager import SubscriptionManager
from ..utils.entity_configs import unused_entity_keys
from .data import CoordinatorData

if TYPE_CHECKING:  # pragma: no cover
    from ..bookings import BookingStore
    from ..computation_engine import ComputationEngine
    from ..integration.controller import BatteryController
    from ..services.notification_service import NotificationService
    from ..state.machine import StateMachine
    from ..state.reader import StateReader
    from ..utils.costs import CostTracker
    from ..utils.daily_totals_store import DailyTotalsStore
    from ..utils.validation import EntityValidator
    from .entity_monitor import EntityMonitor
    from .tick_scheduler import TickScheduler


_LOGGER = logging.getLogger(__name__)

# Tiered periodic task intervals (Issue #291)
# FAST: Time-sensitive control tasks (1 minute)
PERIODIC_INTERVAL_FAST = timedelta(minutes=1)
# MEDIUM: Learning and monitoring tasks (5 minutes)
PERIODIC_INTERVAL_MEDIUM = timedelta(minutes=5)
# SLOW: Slow-changing data tasks (30 minutes)
PERIODIC_INTERVAL_SLOW = timedelta(minutes=30)

# How often to save learning data to storage (prevents data loss on restart)
LEARNING_SAVE_INTERVAL = timedelta(minutes=5)
# Longest the final save waits for any one store (Issue #1142). It matters on
# the unload/reload path only, where each save writes its file before it
# returns: a store write normally takes milliseconds, so this bounds a stuck
# disk, and six stores at this limit is 60 s at worst.
#
# On Home Assistant shutdown nothing waits here. Core sets its state to
# "stopping" before it fires EVENT_HOMEASSISTANT_STOP, and in that state
# Store.async_save only keeps the data and returns; Home Assistant writes the
# files itself in its final-write stage. So on a restart the final save hands
# every store its latest data, in no time, and the limit is never reached.
FINAL_SAVE_STORE_TIMEOUT = 10.0

# How long a button press waits for the load history (#1319), including any wait
# behind reads already queued, so the plan it asked for is not left hanging.
HISTORY_REREAD_TIMEOUT = 60.0

# Solcast startup retry configuration
SOLCAST_STARTUP_RETRY_DELAY = timedelta(seconds=30)
SOLCAST_MAX_STARTUP_RETRIES = 3

# Stale price detection threshold (Issue #291)
# If price sensor hasn't updated in this time, trigger state machine evaluation
STALE_PRICE_THRESHOLD = timedelta(minutes=10)

# Issue #508: battery power must cross this magnitude (kW) to count as a
# physical response. Charging reads negative, discharging positive.
PHYSICAL_RESPONSE_THRESHOLD_KW = 0.3


class LocalShiftCoordinator:
    """Central coordinator: reads external entities, computes state, drives battery.

    This is NOT a DataUpdateCoordinator (we don't poll an API). Instead we
    subscribe to HA entity state changes and run a periodic 1-minute tick.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        self.hass = hass
        self.entry = entry
        # The entry data this coordinator was built from (#1296): a later change
        # to it (pricing source, entity mappings) needs a reload to take effect.
        self.setup_entry_data = dict(entry.data)
        self.data = CoordinatorData()
        self._update_callbacks: list[CALLBACK_TYPE] = []
        # Issue #508: temporary battery-power listener for the active watch
        self._unsub_battery_power_listener: CALLBACK_TYPE | None = None

        # Switch state bridge — switches read/write via these methods
        self._switch_states: dict[str, bool] = dict(SWITCH_DEFAULTS)

        # Helper modules (initialized in async_start)
        self._state_reader: StateReader | None = None
        self._cost_tracker: CostTracker | None = None
        # Issue #1102: snapshot of the day's cost/energy totals, and the
        # shutdown listener that writes it (shutdown does not unload entries).
        self._daily_totals_store: DailyTotalsStore | None = None
        # Issue #1237: deferrable-load bookings, created in async_start.
        self.bookings: BookingStore | None = None
        self._unsub_homeassistant_stop: CALLBACK_TYPE | None = None
        # Issue #1142: the final save on shutdown and on unload. The lock
        # keeps the two from interleaving if both fire; the flag is set once
        # async_start has loaded the forecast stores, so a stop that lands
        # mid-startup cannot write empty data over what is stored.
        self._final_save_lock = asyncio.Lock()
        self._forecast_stores_loaded = False
        self._battery_controller: BatteryController | None = None
        self._notification_service: NotificationService | None = None
        self._computation_engine: ComputationEngine | None = None
        self._state_machine: StateMachine | None = None
        self._entity_validator: EntityValidator | None = None
        self._entity_monitor: EntityMonitor | None = None

        # Decision-outcome record set. Telemetry only — nothing consumes the
        # records to change behaviour since the parameter-learning layer was
        # retired (see learning/telemetry.py).
        self.decision_tracker = None

        # Orchestrators
        self._decision_telemetry: DecisionTelemetry | None = None
        self._forecast_bootstrapper: ForecastBootstrapper | None = None
        self._evaluation_dispatcher: EvaluationDispatcher | None = None
        self._subscription_manager: SubscriptionManager | None = None
        self._tick_scheduler: TickScheduler | None = None
        # Issue #1149: set by async_stop. Checked wherever something that can
        # outlive an unload (a timer, a queued task, a sleeping retry) would
        # otherwise evaluate or re-subscribe on this instance.
        self._stopped = False
        self._stopped_refusal_logged = False

    # ------------------------------------------------------------------
    # Entity ID helpers (read from config entry data)
    # ------------------------------------------------------------------

    def get_entity_id(self, key: str) -> str:
        """Get a configured external entity ID by config key.

        For notify_service, checks options first (new location) then data
        (old location for backward compatibility).

        Returns default from DEFAULT_ENTITY_IDS if key not found.
        """
        # Special handling for notify_service - check options first
        if key == CONF_NOTIFY_SERVICE:
            if key in self.entry.options:
                return self.entry.options[key]
            if key in self.entry.data:
                return self.entry.data[key]
            return ""

        # #1316: the weather entity the reader uses, so health checks watch it.
        # No default: with none configured nothing is read, so nothing is watched.
        if key == CONF_WEATHER_ENTITY:
            return self.entry.options.get(key) or self.entry.data.get(key) or ""

        if key in self.entry.data:
            return self.entry.data[key]

        # Fallback to default if key not in entry data
        from ..const import DEFAULT_ENTITY_IDS

        return DEFAULT_ENTITY_IDS.get(key, "")

    def _is_in_startup_grace(self) -> bool:
        """Check if we're still in the startup grace period.

        Returns True if the state machine has an active startup grace period,
        False otherwise. Used to skip expensive operations during initialization
        when entities may not be populated yet (Issue #551).
        """
        if self._state_machine is None:
            return True
        until = self._state_machine.startup_grace_until
        return until is not None and dt_util.now() < until

    # ------------------------------------------------------------------
    # Sub-object accessors (public API for TickScheduler)
    # ------------------------------------------------------------------

    @property
    def evaluation_dispatcher(self) -> EvaluationDispatcher | None:
        """Return the evaluation dispatcher, if initialized."""
        return self._evaluation_dispatcher

    @property
    def entity_monitor(self) -> EntityMonitor | None:
        """Return the entity monitor, if initialized."""
        return self._entity_monitor

    @property
    def computation_engine(self) -> ComputationEngine | None:
        """Return the computation engine, if initialized."""
        return self._computation_engine

    @property
    def decision_telemetry(self) -> DecisionTelemetry | None:
        """Return the decision-telemetry owner, if initialized."""
        return self._decision_telemetry

    @property
    def state_machine(self) -> StateMachine | None:
        """Return the state machine, if initialized."""
        return self._state_machine

    @property
    def cost_tracker(self) -> CostTracker | None:
        """Return the cost tracker, if initialized."""
        return self._cost_tracker

    @property
    def notification_service(self) -> NotificationService | None:
        """Return the notification service, if initialized."""
        return self._notification_service

    # ------------------------------------------------------------------
    # Options helpers (read from config entry options)
    # ------------------------------------------------------------------

    def get_option(self, key: str, default: Any = None) -> Any:
        """Get a user-configurable option value."""
        return self.entry.options.get(key, default)

    # ------------------------------------------------------------------
    # Switch state bridge
    # ------------------------------------------------------------------

    def get_switch_state(self, key: str) -> bool:
        """Get a switch state by key."""
        return self._switch_states.get(key, SWITCH_DEFAULTS.get(key, False))

    def set_switch_state(self, key: str, value: bool) -> None:
        """Set a switch state and trigger re-evaluation."""
        self._switch_states[key] = value

    # ------------------------------------------------------------------
    # Manual override (Issue #934)
    # ------------------------------------------------------------------

    def set_manual_override(self, active: bool, *, reason: str) -> None:
        """Single stamped entry/exit point for manual override.

        Every writer of ``data.manual_override`` (the select entity's user
        pick, its startup sync, the automatic timeout) MUST go through this
        method rather than assigning the flag directly. Entering manual always
        stamps ``manual_override_set_at`` (mirrored onto the state machine, if
        one exists) so ``DEFAULT_MANUAL_OVERRIDE_TIMEOUT`` applies uniformly to
        every path into manual mode; clearing it always resets the stamp too.

        Args:
            active: True to enter manual override, False to clear it.
            reason: Short attribution for the INFO log — the 27 Aug 2026
                freeze incident had zero log attribution for what entered
                manual, so every call site names itself.

        """
        now = dt_util.now() if active else None
        self.data.manual_override = active
        if not active and self.data.active_mode == BatteryMode.MANUAL:
            # Issue #1279: MANUAL is only the engine's pin while overridden. Left
            # in place, a planner that commits no decision on the hand-back
            # evaluation (no slots, bad SOC, an error) keeps it there, and the
            # state machine sees MANUAL wanted and commanded: stable, with no
            # health check. SELF_CONSUMPTION differs from the commanded MANUAL,
            # so its full recipe runs whatever the planner does.
            self.data.active_mode = BatteryMode.SELF_CONSUMPTION
        self.data.manual_override_set_at = now
        if self._state_machine is not None:
            self._state_machine._manual_override_set_at = now
        _LOGGER.info(
            "Manual override %s (reason=%s)",
            "entered" if active else "cleared",
            reason,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Start listening to entity changes and periodic timer."""
        # Initialize helper modules
        from ..bookings import BookingStore
        from ..computation_engine import ComputationEngine
        from ..const import CONF_PRICING_DATA_SOURCE, DEFAULT_PRICING_DATA_SOURCE
        from ..integration.controller import BatteryController
        from ..pricing import create_provider
        from ..services.notification_service import NotificationService
        from ..state.machine import StateMachine
        from ..state.reader import StateReader
        from ..utils.costs import CostTracker
        from ..utils.daily_totals_store import DailyTotalsStore
        from ..utils.validation import EntityValidator

        pricing_source = self.entry.data.get(
            CONF_PRICING_DATA_SOURCE, DEFAULT_PRICING_DATA_SOURCE
        )
        # Issue #1210: the validator skips entity keys this source never reads.
        self._entity_validator = EntityValidator(
            self.hass, self.get_entity_id, pricing_source
        )

        # Import EntityMonitor
        from .entity_monitor import EntityMonitor

        # Create entity monitor
        self._entity_monitor = EntityMonitor(self)

        # Import TickScheduler
        from .tick_scheduler import TickScheduler

        # Create tick scheduler
        self._tick_scheduler = TickScheduler(self)

        _pricing_provider = create_provider(pricing_source)
        # Issue #1205: price entities may not exist yet right after an HA restart
        self._state_reader = StateReader(
            self.hass,
            self.entry,
            self._entity_validator,
            _pricing_provider,
            startup_grace_active=self._is_in_startup_grace,
        )
        self._cost_tracker = CostTracker(self.hass)
        # Issue #1102: bring back the day's totals before any timer is
        # subscribed, so no tick can accumulate ahead of the restore.
        self._daily_totals_store = DailyTotalsStore(self.hass, self.entry.entry_id)
        await self._daily_totals_store.async_restore(self.data, self._cost_tracker)
        # Issue #1237: bookings survive a restart (each change saves itself).
        self.bookings = BookingStore(
            self.hass, self.entry.entry_id, self._bookings_changed
        )
        await self.bookings.async_load(dt_util.utcnow())
        self.data.load_bookings = self.bookings.as_list(dt_util.utcnow())
        self._unsub_homeassistant_stop = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._handle_homeassistant_stop
        )
        # Issue #1318: the saved switches rule from here on. The switch platform
        # loads only after async_start returns, and until then automation read
        # as on and dry run as off.
        for key, default in SWITCH_DEFAULTS.items():
            self._switch_states[key] = self.entry.options.get(
                f"{SWITCH_STATE_PREFIX}{key}", default
            )
        self._battery_controller = BatteryController(
            self.hass,
            self.get_entity_id,
            get_option_func=self.get_option,
            get_dry_run=lambda: self.get_switch_state("dry_run"),
        )
        self._notification_service = NotificationService(
            self.hass, self.entry, self.get_entity_id, self.get_switch_state
        )
        self._computation_engine = ComputationEngine(
            self.hass, self.entry, self.get_entity_id, self.get_switch_state
        )
        self._state_machine = StateMachine(
            self._battery_controller,
            self._notification_service,
            self.get_switch_state,
            self.get_option,
            self._entity_validator,
            decision_tracker=None,  # Will be set after tracker is initialized
        )

        # Issue #551: Set startup grace period IMMEDIATELY after creating state machine
        # This prevents state machine evaluation during startup before entities populate
        # The grace period must be set before ANY computation that might trigger evaluation
        self._state_machine.set_startup_grace(30)
        self._state_machine.start_grid_charging_listener(self.hass)

        self._decision_telemetry = DecisionTelemetry(self.hass, self.entry)
        await self._decision_telemetry.async_initialize()
        self.decision_tracker = self._decision_telemetry.decision_tracker

        # Re-derive the published status from the persisted record set before
        # sensors first render.
        self._decision_telemetry.restore_runtime_state(self.data)

        # Initialize solar forecast accuracy tracker (Issue #378)
        from ..forecast.solar_accuracy import SolarAccuracyTracker

        self.solar_accuracy_tracker = SolarAccuracyTracker(
            self.hass, self.entry.entry_id
        )
        await self.solar_accuracy_tracker.async_load()

        # Wire solar accuracy tracker to computation engine for forecasting (Issue #513)
        if self._computation_engine is not None:
            self._computation_engine.set_solar_accuracy_tracker(
                self.solar_accuracy_tracker
            )

        if self._decision_telemetry is not None:
            self._decision_telemetry.attach_state_machine(self._state_machine)

        # Set battery target SOC in coordinator data for decision scoring
        self.data.battery_target_soc = float(
            self.get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
        )

        # Collect all external entity IDs to watch
        # NOTE: We don't watch CONF_TESLEMETRY_ALLOW_EXPORT because we change it
        # programmatically and don't want to trigger re-evaluation loops
        #
        # Issue #284: Only monitor entities that affect mode decisions:
        # - Price entities: trigger mode decisions when prices change
        # - Solcast entities: trigger forecast recomputation when solar forecast changes
        # - SOC: triggers target stop when battery reaches target
        #
        # NOT monitored (handled by periodic tick instead):
        # - GRID/BATTERY/SOLAR/LOAD_POWER: only used for cost tracking (1-min tick)
        # - OPERATION_MODE/BACKUP_RESERVE: outputs, health-checked in 1-min tick
        monitored_keys = [
            # Price entities - trigger mode decisions on price changes
            CONF_PRICING_GENERAL_PRICE,
            CONF_PRICING_FEED_IN_PRICE,
            CONF_PRICING_GENERAL_FORECAST,
            CONF_PRICING_FEED_IN_FORECAST,
            CONF_PRICING_PRICE_SPIKE,
            # Solcast entities - trigger forecast recomputation
            CONF_SOLCAST_FORECAST_TODAY,
            CONF_SOLCAST_FORECAST_TOMORROW,
            # SOC - trigger target stop when battery reaches target
            # CONF_TESLEMETRY_SOC,  # REMOVED (Issue #524) - handled by 1-min periodic tick instead
        ]
        # Issue #1210: don't watch mappings the pricing source never reads
        # (the forecast entities under Amber Express).
        unused_keys = unused_entity_keys(pricing_source)
        monitored_entities = [
            self.get_entity_id(key) for key in monitored_keys if key not in unused_keys
        ]

        self._evaluation_dispatcher = EvaluationDispatcher(
            self.hass,
            self.get_entity_id,
            self._read_all_external_state,
            self.notify_listeners,
            self._evaluate_state_machine,
            self._state_machine,
            STALE_PRICE_THRESHOLD,
        )

        dw_end = self._parse_time_option(
            CONF_DEMAND_WINDOW_END,
            DEFAULT_DEMAND_WINDOW_END,
        )
        self._subscription_manager = SubscriptionManager(
            self.hass,
            self._handle_state_change,
            self._handle_fast_tick,
            self._handle_medium_tick,
            self._handle_slow_tick,
            self._handle_midnight_reset,
            self._handle_daily_summary,
            self._handle_learning_save,
            PERIODIC_INTERVAL_FAST,
            PERIODIC_INTERVAL_MEDIUM,
            PERIODIC_INTERVAL_SLOW,
            LEARNING_SAVE_INTERVAL,
        )
        self._subscription_manager.start(monitored_entities, dw_end)

        # Read initial state and compute
        self._read_all_external_state()

        # Issue #349: Check if automation is ready before proceeding
        # This validates that all required inputs are populated
        # Issue #551: Suppress warning during startup grace to reduce log noise
        if self._state_reader is not None:
            self._state_reader.check_automation_ready(self.data, suppress_warning=True)

        # Issue #478: Trigger immediate evaluation if automation just became ready
        # This prevents waiting up to 1 minute for the next periodic tick
        if self._evaluation_dispatcher is not None:
            self._evaluation_dispatcher.maybe_trigger_on_startup_ready(
                lambda: self.data.automation_ready if self.data else False
            )

        # Fetch historical load data in background (runs in thread pool, won't block)
        load_entity_id = self.get_entity_id(CONF_TESLEMETRY_LOAD_POWER)
        await self._computation_engine.async_get_historical_hourly_averages(
            load_entity_id
        )

        # Also fetch recent 1-hour load average for weighted forecasting
        await self._computation_engine.async_get_recent_load_1hr(load_entity_id)

        # Initialize weather correlation for temperature-based load prediction
        await self._computation_engine.async_initialize_weather_correlation()

        # Initialize forecast history storage and load persisted history (Issue #131)
        await self._computation_engine.async_initialize_forecast_history_storage()
        await self._computation_engine.async_load_forecast_history(self.data)

        # Initialize accuracy metrics storage and load persisted metrics (Issue #706)
        await self._computation_engine.async_initialize_accuracy_metrics_storage()
        await self._computation_engine.async_load_accuracy_metrics(self.data)
        # Issue #1142: from here the final save may write these stores back.
        self._forecast_stores_loaded = True

        self._forecast_bootstrapper = ForecastBootstrapper(
            self.hass,
            self.data,
            self.get_entity_id,
            self._read_all_external_state,
            self._compute_derived_values,
            self.notify_listeners,
            self._evaluate_state_machine,
            SOLCAST_STARTUP_RETRY_DELAY,
            SOLCAST_MAX_STARTUP_RETRIES,
        )

        # Issue #1097: learn when export can physically happen before the first
        # plan is computed.
        if self._entity_monitor is not None:
            await self._entity_monitor.refresh_tesla_tariff(at_startup=True)

        # Wait for Solcast data to be ready before computing forecasts
        # This prevents errors when Solcast hasn't initialized yet
        await self._forecast_bootstrapper.wait_for_solcast_and_compute()

        # Refresh weather forecast (startup catch-up)
        await self._refresh_weather_forecast()

        # Note: Startup grace period was set earlier (line 213) immediately after
        # state machine creation to prevent evaluation during startup computation

        inferred_mode = self._state_machine.infer_current_hardware_mode(self.data)

        _LOGGER.info(
            "LocalShift coordinator started, monitoring %d entities, inferred mode: %s",
            len(monitored_entities),
            inferred_mode.value,
        )

        # Log if forecast was computed during startup
        if (
            self._forecast_bootstrapper is not None
            and self._forecast_bootstrapper.forecast_computed_on_startup
        ):
            _LOGGER.info(
                "Initial forecast computed successfully on startup (after %d Solcast retries)",
                self._forecast_bootstrapper.retry_count,
            )

    async def async_stop(self) -> None:
        """Stop listening and clean up.

        Saves every store before the coordinator goes, to prevent data loss.
        """
        _LOGGER.info("LocalShift coordinator stopping")
        self.stop_listening()
        # Save every store before the coordinator goes (Issue #1142)
        await self._final_save("unload")

        # #1347: the repair issue describes a running integration.
        if self._entity_monitor is not None:
            self._entity_monitor.clear_stale_inputs_repair()

        # (backlog-med-004) Clean up historical load cache on shutdown
        if self._computation_engine is not None:
            self._computation_engine.clear_historical_cache()

        _LOGGER.info("LocalShift coordinator stopped")

    def stop_listening(self) -> None:
        """Mark the coordinator stopped and drop every listener and timer.

        The part of async_stop that saves nothing. It is also the whole
        teardown after a failed async_start (Issue #1148): a start that failed
        part way may not have loaded every store, so it must not write them.
        """
        # Issue #1149: first, and before anything awaits. From here on this
        # instance must not evaluate: after a reload a new coordinator is
        # commanding the same battery.
        self._stopped = True
        if self._evaluation_dispatcher is not None:
            self._evaluation_dispatcher.stop()
        if self._state_machine is not None:
            self._state_machine.stop()
        if self._forecast_bootstrapper is not None:
            self._forecast_bootstrapper.stop()
        if self._subscription_manager is not None:
            self._subscription_manager.stop()
        if self._unsub_homeassistant_stop is not None:
            self._unsub_homeassistant_stop()
            self._unsub_homeassistant_stop = None

        # Issue #508: remove the temporary physical-response listener
        self._remove_battery_power_listener()
        if self._state_machine is not None:
            self._state_machine.stop_grid_charging_listener()

    async def _save_learning_data(self) -> None:
        """Save all learning system data to storage.

        The periodic (5-minute) save. Unload and Home Assistant shutdown use
        _final_save instead, which covers these stores and the slower ones.
        """
        # Issue #1102: the day's cost/energy totals ride the same cadence.
        # First, because it swallows its own errors and so cannot block the
        # saves below, while a failure below must not cost the day's totals.
        await self._save_daily_totals()

        if self._decision_telemetry is not None:
            await self._decision_telemetry.async_save_all()

        # Persist solar accuracy samples. The tracker is owned by the
        # coordinator (not the telemetry owner), so async_save_all() misses it.
        # async_save() early-returns unless there are pending changes and
        # swallows its own exceptions, so this is a cheap, safe no-op most
        # ticks and cannot block the orchestrator save above (which runs first
        # to preserve existing behavior). The getattr guard matters because the
        # attribute is only created in async_start and this can run on a
        # failed-startup teardown.
        tracker = getattr(self, "solar_accuracy_tracker", None)
        if tracker is not None:
            await tracker.async_save()

    async def _save_daily_totals(self) -> None:
        """Persist the day's cost and energy totals (Issue #1102).

        A no-op until async_start has created the store and the tracker, so it
        is safe on a failed-startup teardown.
        """
        if self._daily_totals_store is None or self._cost_tracker is None:
            return
        await self._daily_totals_store.async_save(self.data, self._cost_tracker)

    def _final_save_steps(self) -> list[tuple[str, Callable[[], Awaitable[None]]]]:
        """Return every store's save, in the order the final save runs them.

        The day's totals come first (Issue #1102): they are the one store with
        no other copy of the day, so nothing may run ahead of them.
        """
        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            ("daily totals", self._save_daily_totals)
        ]
        if self._decision_telemetry is not None:
            steps.append((
                "decision telemetry",
                self._decision_telemetry.async_save_all,
            ))
        # Created in async_start, so absent on a failed-startup teardown.
        tracker = getattr(self, "solar_accuracy_tracker", None)
        if tracker is not None:
            steps.append(("solar accuracy", tracker.async_save))
        engine = self._computation_engine
        if engine is not None and self._forecast_stores_loaded:
            # These three are otherwise saved on the 30-minute tick (the first
            # two) and once an hour (the last).
            steps.append((
                "forecast history",
                lambda: engine.async_save_forecast_history(self.data),
            ))
            steps.append((
                "accuracy metrics",
                lambda: engine.async_save_accuracy_metrics(self.data),
            ))
            steps.append(("weather correlation", engine.async_save_weather_correlation))
        return steps

    async def _final_save(self, reason: str) -> None:
        """Save every store before the process or the coordinator goes away.

        Issue #1142. Runs on Home Assistant shutdown and on unload. It never
        raises and cannot hang: each store is saved on its own, with its own
        time limit, and a store that fails or runs out of time is logged once
        and skipped so the stores after it are still saved.

        On unload each save writes its file here. On shutdown each save only
        hands Home Assistant the data to write in its final-write stage (see
        FINAL_SAVE_STORE_TIMEOUT), so the order and the time limit have no
        effect there; what matters is that every store is handed its data.

        Saving twice is harmless (every save writes the current state), so
        nothing stops a second run if shutdown and unload both fire; the lock
        only keeps the two runs from interleaving.
        """
        async with self._final_save_lock:
            for name, save in self._final_save_steps():
                limit = asyncio.timeout(FINAL_SAVE_STORE_TIMEOUT)
                try:
                    async with limit:
                        await save()
                except Exception as exc:  # noqa: BLE001
                    # Only the limit above expiring is "not saved in time". A
                    # TimeoutError the store raised itself is its own failure.
                    if isinstance(exc, TimeoutError) and limit.expired():
                        _LOGGER.warning(
                            "Final save (%s): %s not saved within %.0f s, skipped",
                            reason,
                            name,
                            FINAL_SAVE_STORE_TIMEOUT,
                        )
                    else:
                        _LOGGER.warning(
                            "Final save (%s): %s failed: %r", reason, name, exc
                        )

    async def _handle_homeassistant_stop(self, _event: Event) -> None:
        """Save every store when Home Assistant shuts down (Issues #1102, #1142).

        A shutdown or restart does not unload config entries, so async_stop
        never runs on that path; without this every store would be up to one
        save interval old on every restart.
        """
        # The listener fires once and removes itself; drop the handle so
        # async_stop does not try to remove it again.
        self._unsub_homeassistant_stop = None
        await self._final_save("shutdown")

    @callback
    def _handle_learning_save(self, now: datetime) -> None:
        """Periodic save of learning data to prevent data loss on restart.

        Fires every 5 minutes to ensure data is persisted even if HA
        restarts unexpectedly. Shares the same path as the shutdown save so
        the solar accuracy tracker is covered by both.
        """
        self.hass.async_create_task(
            self._save_learning_data(),
            "localshift_periodic_learning_save",
        )

    # ------------------------------------------------------------------
    # Entity update subscription (for sensor/binary_sensor entities)
    # ------------------------------------------------------------------

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Register a callback that fires when data changes.

        Returns a callable to unsubscribe.
        """
        self._update_callbacks.append(update_callback)

        @callback
        def remove_listener() -> None:
            self._update_callbacks.remove(update_callback)

        return remove_listener

    @callback
    def _bookings_changed(self) -> None:
        """Hand the planner the new bookings (issue #1238), then tell listeners."""
        if self.bookings is not None:
            self.data.load_bookings = self.bookings.as_list(dt_util.utcnow())
        self.notify_listeners()

    def notify_listeners(self) -> None:
        """Notify all registered entity listeners of new data."""
        for cb in self._update_callbacks:
            cb()

    # ------------------------------------------------------------------
    # State reading
    # ------------------------------------------------------------------

    def _read_all_external_state(self) -> None:
        """Read current state of all monitored external entities."""
        if self._entity_monitor is not None:
            self._entity_monitor.read_all_external_state()

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    @callback
    def _handle_state_change(self, _event: Event) -> None:
        """Handle a state change from a monitored entity."""
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_state_change(_event)

    @callback
    def _handle_fast_tick(self, now: datetime) -> None:
        """Handle FAST tier periodic tasks (1 minute)."""
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_fast_tick(now)
        # Issue #508: enforce the physical-response watch timeout between events
        self._check_physical_response_watch()

    @callback
    def _handle_medium_tick(self, now: datetime) -> None:
        """Handle MEDIUM tier periodic tasks (5 minutes).

        Delegates to TickScheduler, matching _handle_fast_tick and
        _handle_slow_tick.

        This handler previously carried a duplicate inline copy of the
        scheduler's medium-tick body, in which the solar-accuracy backfill call
        had been replaced by a bare ``pass``. Because SubscriptionManager
        registers *this* method, TickScheduler.handle_medium_tick had no
        production caller and _backfill_solar_actual /
        _flush_completed_periods were unreachable — the solar-accuracy sampler
        never recorded a single period and pending forecasts were never
        evicted. Keep this a thin delegate so the two bodies cannot drift
        again; test_tick_handlers_delegate.py enforces it.
        """
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_medium_tick(now)

    @callback
    def _handle_slow_tick(self, now: datetime) -> None:
        """Handle SLOW tier periodic tasks (30 minutes)."""
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_slow_tick(now)

    @callback
    def _handle_midnight_reset(self, now: datetime) -> None:
        """Reset cost accumulators at midnight."""
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_midnight_reset(now)

    @callback
    def _handle_daily_summary(self, now: datetime) -> None:
        """Send daily summary notification at demand window end."""
        if self._tick_scheduler is not None:
            self._tick_scheduler.handle_daily_summary(now)

    # ------------------------------------------------------------------
    # Computation
    # ------------------------------------------------------------------

    def _compute_derived_values(self) -> None:  # pragma: no cover
        """Compute all derived sensor/binary_sensor values from raw state."""
        if self._computation_engine is not None:
            self._computation_engine.compute_derived_values(self.data)

        # Run shadow optimizer after legacy forecast is computed (Issue #403 Phase 1)
        # This is non-invasive - it only populates shadow_* fields in CoordinatorData

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    async def async_evaluate_state_machine(self) -> None:  # pragma: no cover
        """Compare desired mode with commanded mode and execute transitions.

        Encapsulates the pattern: compute derived values → notify listeners → evaluate state machine.
        """
        await self._evaluate_state_machine()

    async def async_recompute_and_evaluate(
        self, invalidate_decision: bool = True
    ) -> None:
        """Public method for triggering recomputation and state evaluation.

        Called by switch and number platforms when configuration changes.
        Encapsulates the pattern: compute derived values → notify listeners → evaluate state machine.

        Args:
            invalidate_decision: When True (the default), force the next state
                machine evaluation to be an allowed re-decision (#622 gate
                replacement) — used for deliberate config-change re-decision
                points. The load-deviation / solar-event reoptimizers pass False:
                they may update the plan but must NOT grant a mode change.

        """
        if self._state_machine is not None:
            if invalidate_decision:
                self._state_machine.invalidate_decision_fingerprint(
                    "async_recompute_and_evaluate (config change)"
                )
            else:
                # Honour "must NOT grant a mode change" against the plan-charge
                # trigger too: _compute_derived_values below runs the facade out of
                # lock and writes debug_plan_mode_pending, which the evaluation
                # that follows would otherwise read back with zero lag and grant on.
                self._state_machine.suppress_next_plan_charge_grant(
                    "async_recompute_and_evaluate (reoptimize)"
                )
        self._compute_derived_values()
        self.notify_listeners()
        await self.async_evaluate_state_machine()

    def reset_entity_tracking_on_options_change(self) -> None:
        """Reset entity tracking when options change."""
        if self._entity_monitor is not None:
            self._entity_monitor.reset_entity_tracking_on_options_change()

    def reschedule_daily_summary_timer(self) -> None:  # pragma: no cover
        """Reschedule the daily summary timer with current demand_window_end.

        Called when options are updated to pick up new notification time
        without requiring a restart.
        """
        if self._subscription_manager is None or self._stopped:
            return

        dw_end = self._parse_time_option(
            CONF_DEMAND_WINDOW_END,
            DEFAULT_DEMAND_WINDOW_END,
        )
        self._subscription_manager.reschedule_daily_summary(dw_end)

    async def _evaluate_state_machine(self) -> None:
        """Compare desired mode with commanded mode and execute transitions."""
        if self._stopped:
            # Issue #1149: every evaluation path ends here (the coalesce
            # timer, the ticks, the Solcast startup retry, an options change),
            # so this one check covers a task or a sleeping retry that was
            # already queued when the entry was unloaded. The first refusal
            # is a warning: a straggler is harmless, but if this instance is
            # still the live one it has no battery control, and that must
            # not be silent.
            _LOGGER.log(
                logging.DEBUG if self._stopped_refusal_logged else logging.WARNING,
                "Skipping evaluation: coordinator is stopped",
            )
            self._stopped_refusal_logged = True
            return
        if self._state_machine is not None and self._computation_engine is not None:
            await self._state_machine.evaluate_state_machine(
                self.data,
                self._computation_engine,
                read_state_func=self._read_all_external_state,
                notify_func=self.notify_listeners,
                check_automation_ready_func=self._state_reader.check_automation_ready
                if self._state_reader is not None
                else None,
            )
        # Issue #508: start the physical-response listener immediately after a
        # transition may have set a watch (also enforces timeouts between events).
        self._check_physical_response_watch()

    # ------------------------------------------------------------------
    # Physical response watch (Issue #508)
    # ------------------------------------------------------------------

    def _check_physical_response_watch(self) -> None:
        """Maintain the temporary battery-power listener for the active watch.

        No watch (including one cleared by a failed transition) removes any
        lingering listener; an expired watch records the timeout.
        """
        watch = self.data.physical_response_watch
        if watch is None or self._stopped:
            # Stopped (Issue #1149): an evaluation that was mid-flight at
            # unload ends by calling this, and must not subscribe again.
            self._remove_battery_power_listener()
            return
        if dt_util.now() >= watch.timeout_at:
            self._record_physical_response(timed_out=True)
        elif self._unsub_battery_power_listener is None:
            self._unsub_battery_power_listener = async_track_state_change_event(
                self.hass,
                [self.get_entity_id(CONF_TESLEMETRY_BATTERY_POWER)],
                self._on_battery_power_change,
            )

    def _remove_battery_power_listener(self) -> None:
        """Remove the temporary battery-power listener, if any."""
        if self._unsub_battery_power_listener is not None:
            self._unsub_battery_power_listener()
            self._unsub_battery_power_listener = None

    @callback
    def _on_battery_power_change(self, event: Event) -> None:
        """Battery power changed — check for the physical response."""
        watch = self.data.physical_response_watch
        if watch is None:
            return
        new_state = event.data.get("new_state")
        try:
            power = float(new_state.state)
        except (AttributeError, TypeError, ValueError):
            return
        now = dt_util.now()
        if now >= watch.timeout_at:
            self._record_physical_response(timed_out=True)
            return
        detected = (
            power <= -PHYSICAL_RESPONSE_THRESHOLD_KW
            if watch.expected_direction == "charging"
            else power >= PHYSICAL_RESPONSE_THRESHOLD_KW
        )
        if detected:
            self._record_physical_response(timed_out=False)

    def _record_physical_response(self, *, timed_out: bool) -> None:
        """Finalize the active watch as detected or timed out."""
        watch = self.data.physical_response_watch
        if watch is None:
            return
        now = dt_util.now()
        lag_seconds: float | None = None
        if timed_out:
            self.data.physical_response_timed_out = True
            _LOGGER.info(
                "Physical response to %s timed out after %.0fs",
                watch.target_mode.value,
                (now - watch.decision_timestamp).total_seconds(),
            )
        else:
            lag_seconds = (now - watch.decision_timestamp).total_seconds()
            self.data.physical_response_lag_seconds = lag_seconds
            self.data.physical_response_timed_out = False
            _LOGGER.info(
                "Physical response to %s observed in %.2fs",
                watch.target_mode.value,
                lag_seconds,
            )
        # Backfill the history entry this watch belongs to
        if self.data.decision_lag_history:
            last = self.data.decision_lag_history[-1]
            if last.get("decision_time") == watch.decision_timestamp.isoformat():
                last["timed_out"] = timed_out
                last["physical_lag"] = (
                    round(lag_seconds, 2) if lag_seconds is not None else None
                )
        self.data.physical_response_watch = None
        self._remove_battery_power_listener()
        self.notify_listeners()

    # ------------------------------------------------------------------
    # Battery mode control (for select entity - Issue #382)
    # ------------------------------------------------------------------

    async def async_set_battery_mode(self, mode: BatteryMode) -> bool:
        """Set battery to a specific mode.

        Used by the select entity for manual mode control.
        Returns True if successful, False otherwise.

        Args:
            mode: The BatteryMode to set.

        Returns:
            True if the mode was set successfully, False otherwise.

        """
        if self._battery_controller is None:
            _LOGGER.error("Battery controller not available")
            return False

        dry_run = False
        success = False

        # Issue #1160: mark the write in flight, as automated transitions do,
        # so the grid-charging listener does not revert it against the old
        # commanded mode. Issue #1295: it also takes the evaluation lock, so an
        # automated recipe in flight is cancelled and this write lands last.
        in_flight = (
            self._state_machine.manual_mode_write()
            if self._state_machine is not None
            else nullcontext()
        )
        async with in_flight:
            # Issue #1320: read Dry Run once the write may start, after any wait
            # for the recipe in flight, so turning it on during the wait holds.
            dry_run = self.get_switch_state("dry_run")
            if mode == BatteryMode.SELF_CONSUMPTION:
                success = await self._battery_controller.set_self_consumption(
                    self.data, dry_run
                )
            elif mode == BatteryMode.GRID_CHARGING:
                battery_target = float(
                    self.get_option(CONF_BATTERY_TARGET, DEFAULT_BATTERY_TARGET)
                )
                success = await self._battery_controller.set_force_charge(
                    self.data, dry_run, target_soc=battery_target
                )
            elif mode == BatteryMode.BOOST_CHARGING:
                success = await self._battery_controller.set_boost_charge(
                    self.data, dry_run
                )
            elif mode == BatteryMode.SPIKE_DISCHARGE:
                # Check if conservative mode is enabled and use spike_reserve_soc if available
                reserve_soc = (
                    self.data.spike_reserve_soc
                    if self.data.spike_in_conservative_mode
                    else None
                )
                success = await self._battery_controller.set_force_discharge(
                    self.data, dry_run, reserve_soc=reserve_soc
                )
            elif mode == BatteryMode.PROACTIVE_EXPORT:
                success = await self._battery_controller.set_proactive_export(
                    self.data, dry_run
                )
            else:
                _LOGGER.warning("Unsupported battery mode: %s", mode)
                return False

        if not success and self._battery_controller.stopped_by_dry_run is True:
            # Issue #1374: Dry Run went on mid-write. The operator's pick stands,
            # as a pick made with Dry Run on does (#1320); no failure to report.
            _LOGGER.warning(
                "Dry Run turned on mid-write; keeping the pick %s", mode.value
            )
            success = True
        if success:
            _LOGGER.info("Battery mode set to %s (dry_run=%s)", mode.value, dry_run)
            # Update commanded mode in state machine
            if self._state_machine is not None:
                self._state_machine.set_commanded_mode(mode)
        else:
            _LOGGER.error("Failed to set battery mode to %s", mode.value)

        return success

    async def async_set_self_consumption(self) -> bool:
        """Set battery to self consumption mode.

        Used by automation switch when automation is disabled.
        Returns True if the write landed (#1294). With Dry Run on nothing is
        written and it returns True (#1320), as the select path does.
        """
        if self._battery_controller is None:
            # Setup has not finished: nothing is running, so there is nothing to
            # write and the switch must still be able to turn automation off.
            return True
        in_flight = (
            self._state_machine.manual_mode_write()
            if self._state_machine is not None
            else nullcontext()
        )
        # Issue #1295: serialised with evaluations, as a select pick is.
        async with in_flight:
            ok = await self._battery_controller.set_self_consumption(
                self.data, self.get_switch_state("dry_run")
            )
            # Issue #1374: stopped because Dry Run went on mid-write counts as
            # the dry-run success above, so automation stays off.
            return ok or self._battery_controller.stopped_by_dry_run is True

    # ------------------------------------------------------------------
    # Helper methods
    # ------------------------------------------------------------------

    def _parse_time_option(self, key: str, default: str) -> time:
        """Parse a time string option (HH:MM:SS) into a time object."""
        if self._entity_monitor is not None:
            return self._entity_monitor.parse_time_option(key, default)
        # Fallback if entity_monitor not initialized
        parts = default.split(":")
        return time(
            int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0
        )

    async def async_refresh_historical_cache(self) -> bool:
        """Re-read the load history now (#1319).

        The old profile stays in place until the new one has loaded, so no plan
        is ever built without one. Returns False if the read failed or came
        back too short, or did not finish within HISTORY_REREAD_TIMEOUT.
        """
        if self._computation_engine is None:
            return False
        try:
            # A timeout cancels the wait and releases the fetcher's lock; the
            # recorder's own thread runs on and its result is dropped.
            async with asyncio.timeout(HISTORY_REREAD_TIMEOUT):
                loaded = await self._computation_engine.async_refresh_historical_load(
                    self.get_entity_id(CONF_TESLEMETRY_LOAD_POWER)
                )
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Load history re-read failed", exc_info=True)
            return False
        if not loaded:
            _LOGGER.warning("Load history re-read gave too little data")
        return loaded

    @property
    def has_load_history(self) -> bool:
        """Whether a load profile is cached now."""
        return bool(
            self._computation_engine and self._computation_engine._historical_load_cache
        )

    async def _refresh_weather_forecast(self) -> None:
        """Refresh temperature forecast from weather entity."""
        if self._entity_monitor is not None:
            await self._entity_monitor.refresh_weather_forecast()
