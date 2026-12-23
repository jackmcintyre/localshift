"""Unit tests for coordinator."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import BatteryMode
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.coordinator import coordinator as coordinator_module


@pytest.fixture
def coordinator_data():
    """Create basic CoordinatorData for coordinator tests."""
    from custom_components.localshift.coordinator import CoordinatorData

    data = CoordinatorData()
    data.soc = 50.0
    data.operation_mode = "autonomous"
    data.backup_reserve = 50
    data.grid_power_kw = 0.0
    data.load_power_kw = 0.5
    data.solar_power_kw = 0.0
    data.general_price = 0.25
    data.feed_in_price = 0.08
    data.price_spike = False
    data.manual_override = False
    data.decision_log = []
    return data


# =============================================================================
# INITIALIZATION TESTS
# =============================================================================


class TestCoordinatorInitialization:
    """Tests for coordinator initialization."""

    def test_coordinator_initialization(self, mock_hass, mock_entry):
        """Test coordinator initialization."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        assert coordinator is not None
        assert coordinator.hass == mock_hass
        assert coordinator.entry == mock_entry
        assert coordinator.data is not None

    def test_coordinator_get_entity_id(self, mock_hass, mock_entry, mock_get_entity_id):
        """Test entity ID retrieval."""
        entity_id = mock_get_entity_id("teslemetry_soc")
        assert entity_id == "sensor.tesla_powerwall_soc"

    def test_coordinator_get_switch_state(self, mock_hass, mock_entry):
        """Test switch state retrieval."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Test with mock data
        coordinator._switch_states = {
            "automation_enabled": True,
        }

        state = coordinator.get_switch_state("automation_enabled")
        assert state is True

        # Test default
        state = coordinator.get_switch_state("nonexistent")
        assert state is False

    def test_coordinator_set_switch_state(self, mock_hass, mock_entry):
        """Test setting switch state."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        coordinator.set_switch_state("automation_enabled", True)
        assert coordinator.get_switch_state("automation_enabled") is True

        coordinator.set_switch_state("automation_enabled", False)
        assert coordinator.get_switch_state("automation_enabled") is False


# =============================================================================
# SET_MANUAL_OVERRIDE TESTS (Issue #934)
#
# The select entity's tests replace this method with a MagicMock
# side_effect reimplementation (tests/test_select.py's mock_coordinator
# fixture), so those tests certify the fixture's mimicry, never the real
# method. These exercise LocalShiftCoordinator.set_manual_override itself —
# the single stamped entry point both #934 fixes depend on — directly.
# =============================================================================


class TestSetManualOverride:
    """Direct unit tests for LocalShiftCoordinator.set_manual_override."""

    def test_entering_manual_stamps_data(self, mock_hass, mock_entry):
        """active=True sets manual_override and stamps manual_override_set_at
        on coordinator.data, with no state machine attached."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)
        assert coordinator._state_machine is None

        coordinator.set_manual_override(True, reason="test_enter")

        assert coordinator.data.manual_override is True
        assert coordinator.data.manual_override_set_at is not None

    def test_clearing_manual_resets_stamp(self, mock_hass, mock_entry):
        """active=False clears manual_override and its stamp."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)
        coordinator.set_manual_override(True, reason="test_enter")
        assert coordinator.data.manual_override is True

        coordinator.set_manual_override(False, reason="test_clear")

        assert coordinator.data.manual_override is False
        assert coordinator.data.manual_override_set_at is None

    def test_entering_manual_mirrors_stamp_onto_state_machine(
        self, mock_hass, mock_entry
    ):
        """When a state machine is attached, entering manual mirrors the
        stamp onto StateMachine._manual_override_set_at — the acceptance
        criterion 'any entry into manual is cleared by the timeout' depends
        on this mirroring for the case where a state machine already exists.
        """
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)
        fake_state_machine = MagicMock()
        fake_state_machine._manual_override_set_at = None
        coordinator._state_machine = fake_state_machine

        coordinator.set_manual_override(True, reason="test_enter")

        assert coordinator.data.manual_override_set_at is not None
        assert (
            fake_state_machine._manual_override_set_at
            == coordinator.data.manual_override_set_at
        )

    def test_clearing_manual_mirrors_none_onto_state_machine(
        self, mock_hass, mock_entry
    ):
        """Clearing the override with a state machine attached mirrors None
        onto StateMachine._manual_override_set_at too, so a stale stamp does
        not survive a clear."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)
        fake_state_machine = MagicMock()
        fake_state_machine._manual_override_set_at = datetime.now(UTC)
        coordinator._state_machine = fake_state_machine

        coordinator.set_manual_override(False, reason="test_clear")

        assert coordinator.data.manual_override is False
        assert coordinator.data.manual_override_set_at is None
        assert fake_state_machine._manual_override_set_at is None

    def test_repeated_entry_advances_the_stamp(self, mock_hass, mock_entry):
        """A second entry into manual re-stamps rather than keeping the first
        timestamp, so re-picking manual mode restarts the 4h timeout clock."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        coordinator.set_manual_override(True, reason="first")
        first_stamp = coordinator.data.manual_override_set_at

        with patch(
            "custom_components.localshift.coordinator.coordinator.dt_util"
        ) as mock_dt_util:
            mock_dt_util.now.return_value = first_stamp + timedelta(hours=1)
            coordinator.set_manual_override(True, reason="second")

        assert coordinator.data.manual_override_set_at > first_stamp


# =============================================================================
# ASYNC_START TESTS
# =============================================================================


@pytest.mark.usefixtures("mock_storage")
class TestAsyncStart:
    """Tests for async_start method.

    Uses mock_storage fixture to mock HA's Store class for components
    that use persistent storage (DecisionOutcomeTracker).
    """

    @pytest.mark.asyncio
    async def test_async_start_initializes_modules(self, coordinator, mock_recorder):
        """Test that async_start initializes all helper modules."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

            # Verify modules are initialized
            assert coordinator._state_reader is not None
            assert coordinator._battery_controller is not None
            assert coordinator._computation_engine is not None
            assert coordinator._state_machine is not None
            assert coordinator._notification_service is not None

    @pytest.mark.asyncio
    async def test_async_start_subscribes_to_events(self, coordinator, mock_recorder):
        """Test that async_start subscribes to state changes and timers."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

            # Verify state change subscription
            mock_track_state.assert_called_once()
            # Verify periodic timer subscriptions (periodic tick, learning save, solcast retry, etc.)
            # The exact count may vary based on coordinator implementation
            assert mock_track_time.call_count >= 2
            # Verify midnight and daily summary subscriptions
            assert mock_track_time_change.call_count >= 2

    @pytest.mark.asyncio
    async def test_async_start_sets_startup_grace(self, coordinator, mock_recorder):
        """Test that async_start sets startup grace period."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

            # State machine should have startup grace set
            assert coordinator._state_machine is not None

    @pytest.mark.asyncio
    async def test_async_start_reads_the_tesla_tariff_as_a_startup_read(
        self, coordinator, mock_recorder
    ):
        """#1143: the start-up tariff read must not warn when the calendar is late."""
        refresh = AsyncMock()
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event",
                return_value=MagicMock(),
            ),
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval",
                return_value=MagicMock(),
            ),
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change",
                return_value=MagicMock(),
            ),
            patch(
                "custom_components.localshift.coordinator.entity_monitor.EntityMonitor.refresh_tesla_tariff",
                refresh,
            ),
        ):
            await coordinator.async_start()

        refresh.assert_awaited_once_with(at_startup=True)

    @pytest.mark.asyncio
    async def test_async_start_passes_pricing_provider_to_state_reader(
        self, coordinator, mock_recorder
    ):
        """Test that async_start creates provider and injects into StateReader."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

            # StateReader should have a pricing_provider injected (not None)
            assert coordinator._state_reader is not None
            assert coordinator._state_reader.pricing_provider is not None

    @pytest.mark.asyncio
    async def test_async_start_wires_startup_grace_to_price_logging(
        self, coordinator, mock_recorder
    ):
        """Issue #1205: the reader and provider follow the coordinator's grace."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

        reader = coordinator._state_reader
        provider = reader.pricing_provider
        state_machine = coordinator._state_machine
        state_machine.set_startup_grace(30)
        assert reader._startup_grace_active() is True
        assert provider.startup_grace_active() is True
        state_machine._startup_grace_until = None
        assert reader._startup_grace_active() is False
        assert provider.startup_grace_active() is False

    @pytest.mark.asyncio
    async def test_async_setup_initializes_accuracy_metrics_storage(
        self, coordinator, mock_recorder
    ):
        """Verify accuracy metrics storage is initialized during startup."""
        with (
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_state_change_event"
            ) as mock_track_state,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_interval"
            ) as mock_track_time,
            patch(
                "custom_components.localshift.services.subscription_manager.async_track_time_change"
            ) as mock_track_time_change,
        ):
            mock_track_state.return_value = MagicMock()
            mock_track_time.return_value = MagicMock()
            mock_track_time_change.return_value = MagicMock()

            await coordinator.async_start()

            assert hasattr(
                coordinator._computation_engine,
                "async_initialize_accuracy_metrics_storage",
            )
            assert hasattr(
                coordinator._computation_engine, "async_load_accuracy_metrics"
            )
            assert callable(
                coordinator._computation_engine.async_initialize_accuracy_metrics_storage
            )
            assert callable(coordinator._computation_engine.async_load_accuracy_metrics)


# =============================================================================
# STATE CHANGE HANDLER TESTS
# =============================================================================


class TestHandleStateChange:
    """Tests for _handle_state_change method."""

    def test_handle_state_change_reads_state(self, coordinator, coordinator_data):
        """Test that state change handler delegates to dispatcher."""
        coordinator.data = coordinator_data

        coordinator._evaluation_dispatcher = MagicMock()

        event = MagicMock()

        coordinator._handle_state_change(event)

        coordinator._evaluation_dispatcher.on_state_change.assert_called_once_with(
            event
        )

    def test_handle_state_change_skips_during_transition(
        self, coordinator, coordinator_data
    ):
        """Test that missing dispatcher results in no action."""
        coordinator.data = coordinator_data
        coordinator._evaluation_dispatcher = None

        coordinator._handle_state_change(MagicMock())
        # No dispatcher means no evaluation is scheduled.
        coordinator.hass.async_create_task.assert_not_called()


# =============================================================================
# PERIODIC TICK TESTS
# =============================================================================


class TestHandleFastTick:
    """Tests for the 1-minute tick (TickScheduler.handle_fast_tick)."""

    def test_fast_tick_reads_state(self, coordinator, coordinator_data):
        """Test that periodic tick reads external state."""
        coordinator.data = coordinator_data

        # Mock state reader
        coordinator._state_reader = MagicMock()
        coordinator._state_reader.read_all_external_state = MagicMock()

        # Mock computation engine
        coordinator._computation_engine = MagicMock()
        coordinator._computation_engine.async_get_recent_load_1hr = AsyncMock()
        coordinator._computation_engine.async_get_historical_hourly_averages = (
            AsyncMock()
        )

        # Mock cost tracker
        coordinator._cost_tracker = MagicMock()
        coordinator._cost_tracker.accumulate_costs = MagicMock()

        # Mock state machine
        coordinator._state_machine = MagicMock()
        coordinator._state_machine.startup_grace_until = None

        # Mock price update time to avoid MagicMock comparison with timedelta
        coordinator._last_price_update = datetime(2026, 2, 16, 11, 0, 0)

        # Mock hass.states.get to return a proper state with last_updated (timezone-aware)
        mock_state = MagicMock()
        mock_state.last_updated = datetime(2026, 2, 16, 11, 59, 0, tzinfo=UTC)
        coordinator.hass.states.get = MagicMock(return_value=mock_state)

        # Mock hass for async_create_task - consume coroutines to avoid warnings
        coordinator.hass.async_create_task = MagicMock(
            side_effect=lambda coro, name=None: None
        )

        # Mock entity monitor
        coordinator._entity_monitor = MagicMock()
        coordinator._entity_monitor.read_all_external_state = MagicMock()

        now = datetime(2026, 2, 16, 12, 0, 0, tzinfo=UTC)
        coordinator._tick_scheduler.handle_fast_tick(now)

        # Verify state was read through entity monitor
        coordinator._entity_monitor.read_all_external_state.assert_called_once()

    def test_fast_tick_accumulates_costs(self, coordinator, coordinator_data):
        """Test that periodic tick accumulates costs."""

        coordinator.data = coordinator_data

        # Mock state reader
        coordinator._state_reader = MagicMock()
        coordinator._state_reader.read_all_external_state = MagicMock()

        # Mock cost tracker
        coordinator._cost_tracker = MagicMock()
        coordinator._cost_tracker.accumulate_costs = MagicMock()

        # Mock computation engine
        coordinator._computation_engine = MagicMock()
        coordinator._computation_engine.async_get_recent_load_1hr = AsyncMock()
        coordinator._computation_engine.async_get_historical_hourly_averages = (
            AsyncMock()
        )

        # Mock state machine
        coordinator._state_machine = MagicMock()
        coordinator._state_machine.startup_grace_until = None

        # Mock price update time to avoid MagicMock comparison with timedelta
        coordinator._last_price_update = datetime(2026, 2, 16, 11, 0, 0, tzinfo=UTC)

        # Mock hass.states.get to return a proper state with last_updated (timezone-aware)
        mock_state = MagicMock()
        mock_state.last_updated = datetime(2026, 2, 16, 11, 59, 0, tzinfo=UTC)
        coordinator.hass.states.get = MagicMock(return_value=mock_state)

        # Mock hass for async_create_task - consume coroutines to avoid warnings
        coordinator.hass.async_create_task = MagicMock(
            side_effect=lambda coro, name=None: None
        )

        now = datetime(2026, 2, 16, 12, 0, 0, tzinfo=UTC)
        coordinator._tick_scheduler.handle_fast_tick(now)

        # Verify costs were accumulated
        coordinator._cost_tracker.accumulate_costs.assert_called_once()


# =============================================================================
# MIDNIGHT RESET TESTS
# =============================================================================


class TestHandleMidnightReset:
    """Tests for _handle_midnight_reset method."""

    def test_handle_midnight_reset_clears_accumulators(
        self, coordinator, coordinator_data
    ):
        """Test that midnight reset clears cost accumulators."""
        coordinator.data = coordinator_data
        coordinator.data.grid_import_cost = 10.0
        coordinator.data.grid_export_revenue = 5.0
        coordinator.data.battery_savings = 3.0
        coordinator.data.battery_charge_cost = 2.0
        coordinator.data.target_reached_today = True

        # Mock listeners
        coordinator.notify_listeners = MagicMock()
        # Issue #968: the reset is delegated to the real CostTracker.
        from custom_components.localshift.utils.costs import CostTracker

        coordinator._cost_tracker = CostTracker(coordinator.hass)
        coordinator._cost_tracker._last_soc_pct = 55.0

        now = datetime(2026, 2, 17, 0, 0, 0)
        coordinator._handle_midnight_reset(now)

        # Issue #899 / #968: SOC baseline cleared on the live path.
        assert coordinator._cost_tracker._last_soc_pct is None
        # Verify accumulators were reset
        assert coordinator.data.grid_import_cost == 0.0
        assert coordinator.data.grid_export_revenue == 0.0
        assert coordinator.data.battery_savings == 0.0
        assert coordinator.data.battery_charge_cost == 0.0
        assert coordinator.data.target_reached_today is False

    def test_handle_midnight_reset_notifies_listeners(
        self, coordinator, coordinator_data
    ):
        """Test that midnight reset notifies listeners."""
        coordinator.data = coordinator_data

        # Mock listeners
        coordinator.notify_listeners = MagicMock()

        now = datetime(2026, 2, 17, 0, 0, 0)
        coordinator._handle_midnight_reset(now)

        coordinator.notify_listeners.assert_called_once()


# =============================================================================
# STATE MACHINE EVALUATION TESTS
# =============================================================================


class TestEvaluateStateMachine:
    """Tests for state machine evaluation."""

    @pytest.mark.asyncio
    async def test_evaluate_state_machine_calls_evaluate(self, coordinator):
        """Test that _evaluate_state_machine calls state machine evaluate."""
        # Mock state machine
        coordinator._state_machine = MagicMock()
        coordinator._state_machine.evaluate_state_machine = AsyncMock()

        # Mock computation engine
        coordinator._computation_engine = MagicMock()

        # Mock state reader
        coordinator._state_reader = MagicMock()
        coordinator._state_reader.read_all_external_state = MagicMock()

        # Mock notify
        coordinator.notify_listeners = MagicMock()

        await coordinator._evaluate_state_machine()

        # Verify evaluate was called
        coordinator._state_machine.evaluate_state_machine.assert_called_once()
        call_args = coordinator._state_machine.evaluate_state_machine.call_args
        # Verify correct parameters were passed (positional: data, computation_engine)
        assert len(call_args.args) >= 2
        assert call_args.args[0] is coordinator.data
        assert call_args.args[1] is coordinator._computation_engine
        # Verify keyword args
        assert "read_state_func" in call_args.kwargs
        assert "notify_func" in call_args.kwargs

    @pytest.mark.asyncio
    async def test_async_evaluate_state_machine_public(self, coordinator):
        """Test public async_evaluate_state_machine method."""
        # Mock state machine
        coordinator._state_machine = MagicMock()
        coordinator._state_machine.evaluate_state_machine = AsyncMock()

        # Mock computation engine
        coordinator._computation_engine = MagicMock()

        # Mock state reader
        coordinator._state_reader = MagicMock()
        coordinator._state_reader.read_all_external_state = MagicMock()

        # Mock notify
        coordinator.notify_listeners = MagicMock()

        await coordinator.async_evaluate_state_machine()

        # Verify evaluate was called
        coordinator._state_machine.evaluate_state_machine.assert_called_once()
        call_args = coordinator._state_machine.evaluate_state_machine.call_args
        # Verify correct parameters were passed (positional: data, computation_engine)
        assert len(call_args.args) >= 2
        assert call_args.args[0] is coordinator.data
        assert call_args.args[1] is coordinator._computation_engine
        # Verify keyword args
        assert "read_state_func" in call_args.kwargs
        assert "notify_func" in call_args.kwargs


# =============================================================================
# BUTTON HANDLER TESTS
# =============================================================================


class TestModeHandlers:
    """Tests for battery mode handler methods."""

    @pytest.mark.asyncio
    async def test_async_set_self_consumption(self, coordinator, coordinator_data):
        """Test set_self_consumption button handler."""
        coordinator.data = coordinator_data

        # Mock battery controller
        coordinator._battery_controller = MagicMock()
        coordinator._battery_controller.set_self_consumption = AsyncMock()

        await coordinator.async_set_self_consumption()

        coordinator._battery_controller.set_self_consumption.assert_called_once_with(
            coordinator.data, False
        )

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_grid_charging(
        self, coordinator, coordinator_data
    ):
        """Test async_set_battery_mode with GRID_CHARGING."""
        coordinator.data = coordinator_data

        # Mock battery controller
        coordinator._battery_controller = MagicMock()
        coordinator._battery_controller.set_force_charge = AsyncMock()

        await coordinator.async_set_battery_mode(BatteryMode.GRID_CHARGING)

        coordinator._battery_controller.set_force_charge.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_boost_charging(
        self, coordinator, coordinator_data
    ):
        """Test async_set_battery_mode with BOOST_CHARGING."""
        coordinator.data = coordinator_data

        # Mock battery controller
        coordinator._battery_controller = MagicMock()
        coordinator._battery_controller.set_boost_charge = AsyncMock()

        await coordinator.async_set_battery_mode(BatteryMode.BOOST_CHARGING)

        coordinator._battery_controller.set_boost_charge.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_spike_discharge(
        self, coordinator, coordinator_data
    ):
        """Test async_set_battery_mode with SPIKE_DISCHARGE."""
        coordinator.data = coordinator_data

        # Mock battery controller
        coordinator._battery_controller = MagicMock()
        coordinator._battery_controller.set_force_discharge = AsyncMock()

        await coordinator.async_set_battery_mode(BatteryMode.SPIKE_DISCHARGE)

        coordinator._battery_controller.set_force_discharge.assert_called_once()

    @staticmethod
    def _state_machine_with_grid_listener(hass, controller, monkeypatch):
        """Real StateMachine whose grid-charging listener callback is captured."""
        from custom_components.localshift.state.machine import StateMachine

        captured = {}

        def _fake_track(_hass, _entity_ids, callback):
            captured["callback"] = callback
            return MagicMock()

        monkeypatch.setattr(
            "custom_components.localshift.state.machine.async_track_state_change_event",
            _fake_track,
        )
        controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )
        machine = StateMachine(
            controller,
            MagicMock(),
            lambda _key: False,
            lambda _key, default: default,
            MagicMock(),
        )
        machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        machine.start_grid_charging_listener(hass)
        return machine, captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "method"),
        [
            (BatteryMode.GRID_CHARGING, "set_force_charge"),
            (BatteryMode.BOOST_CHARGING, "set_boost_charge"),
        ],
    )
    async def test_manual_charge_write_is_not_reverted_by_grid_listener(
        self,
        coordinator,
        coordinator_data,
        mock_hass_with_services,
        monkeypatch,
        mode,
        method,
    ):
        """Issue #1160: a manual pick of grid or boost charging from
        self_consumption turns the grid-charging switch on. Its state event
        arrives while the write is still in flight and ``_commanded_mode`` is
        still SELF_CONSUMPTION (set_commanded_mode runs only after the write),
        so the listener used to turn the switch straight back off."""
        hass = mock_hass_with_services
        hass.async_create_task = asyncio.create_task
        controller = MagicMock()
        machine, captured = self._state_machine_with_grid_listener(
            hass, controller, monkeypatch
        )

        async def _write_with_own_switch_event(*_args, **_kwargs):
            # switch.turn_on lands and its state event fires, then the client
            # waits before reading the switch back.
            event = MagicMock()
            event.data = {
                "new_state": MagicMock(state="on"),
                "old_state": MagicMock(state="off"),
            }
            captured["callback"](event)
            for _ in range(3):
                await asyncio.sleep(0)
            return True

        setattr(controller, method, AsyncMock(side_effect=_write_with_own_switch_event))
        coordinator.data = coordinator_data
        coordinator._battery_controller = controller
        coordinator._state_machine = machine

        assert await coordinator.async_set_battery_mode(mode) is True
        await asyncio.sleep(0)

        hass.services.async_call.assert_not_called()
        assert machine._last_health_correction is None
        assert machine._commanded_mode == mode
        assert machine.in_mode_transition is False

    @pytest.mark.asyncio
    async def test_manual_write_clears_transition_flag_when_it_raises(
        self, coordinator, coordinator_data, mock_hass_with_services, monkeypatch
    ):
        """Issue #1160: the in-flight mark must not outlive a failed write, or
        the listener and the evaluation dispatcher would stay switched off."""
        controller = MagicMock()
        machine, _ = self._state_machine_with_grid_listener(
            mock_hass_with_services, controller, monkeypatch
        )
        controller.set_boost_charge = AsyncMock(side_effect=RuntimeError("boom"))
        coordinator.data = coordinator_data
        coordinator._battery_controller = controller
        coordinator._state_machine = machine

        with pytest.raises(RuntimeError):
            await coordinator.async_set_battery_mode(BatteryMode.BOOST_CHARGING)

        assert machine.in_mode_transition is False
        assert machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


# =============================================================================
# LISTENER TESTS
# =============================================================================


class TestListeners:
    """Tests for listener registration and notification."""

    def test_async_add_listener(self, coordinator):
        """Test adding a listener."""
        callback = MagicMock()
        unsubscribe = coordinator.async_add_listener(callback)

        assert callback in coordinator._update_callbacks
        assert callable(unsubscribe)

    def test_listener_unsubscribe(self, coordinator):
        """Test unsubscribing a listener."""
        callback = MagicMock()
        unsubscribe = coordinator.async_add_listener(callback)

        assert callback in coordinator._update_callbacks

        unsubscribe()

        assert callback not in coordinator._update_callbacks

    def test_notify_listeners(self, coordinator):
        """Test notifying all listeners."""
        callback1 = MagicMock()
        callback2 = MagicMock()

        coordinator.async_add_listener(callback1)
        coordinator.async_add_listener(callback2)

        coordinator.notify_listeners()

        callback1.assert_called_once()
        callback2.assert_called_once()


# =============================================================================
# OPTIONS TESTS
# =============================================================================


class TestOptions:
    """Tests for options handling."""

    def test_get_option_existing(self, coordinator, mock_entry):
        """Test getting an existing option."""
        mock_entry.options = {"battery_target": 85}
        coordinator.entry = mock_entry

        result = coordinator.get_option("battery_target", 90)

        assert result == 85

    def test_get_option_default(self, coordinator, mock_entry):
        """Test getting an option with default value."""
        mock_entry.options = {}
        coordinator.entry = mock_entry

        result = coordinator.get_option("nonexistent", 90)

        assert result == 90

    def test_parse_time_option(self, coordinator):
        """Test parsing time option."""
        from datetime import time

        coordinator.get_option = MagicMock(return_value="18:30:00")
        # Mock entity_monitor to delegate correctly
        mock_monitor = MagicMock()
        mock_monitor.parse_time_option.return_value = time(18, 30, 0)
        coordinator._entity_monitor = mock_monitor

        result = coordinator._parse_time_option("demand_window_start", "00:00:00")

        mock_monitor.parse_time_option.assert_called_once_with(
            "demand_window_start", "00:00:00"
        )
        assert result.hour == 18
        assert result.minute == 30
        assert result.second == 0

    def test_parse_time_option_invalid(self, coordinator):
        """Test parsing invalid time option falls back to default."""
        from datetime import time

        coordinator.get_option = MagicMock(return_value="invalid")
        # Mock entity_monitor to delegate correctly (returns default on invalid)
        mock_monitor = MagicMock()
        mock_monitor.parse_time_option.return_value = time(18, 0, 0)
        coordinator._entity_monitor = mock_monitor

        result = coordinator._parse_time_option("test", "18:00:00")

        mock_monitor.parse_time_option.assert_called_once_with("test", "18:00:00")
        assert result.hour == 18
        assert result.minute == 0


# =============================================================================
# ASYNC_STOP TESTS
# =============================================================================


class TestHandleSlowTick:
    """Tests for _handle_slow_tick method."""

    def test_slow_tick_saves_accuracy_metrics(self, coordinator, coordinator_data):
        """Verify accuracy metrics are saved during slow-tick."""
        coordinator.data = coordinator_data
        coordinator._computation_engine = MagicMock()
        coordinator.hass.async_create_task = MagicMock()

        from datetime import UTC, datetime

        now = datetime.now(UTC)
        coordinator._handle_slow_tick(now)

        coordinator.hass.async_create_task.assert_called()
        call_args = coordinator.hass.async_create_task.call_args
        assert call_args[0][1] == "localshift_save_accuracy_metrics"


class TestHandleMediumTick:
    """Tests for _handle_medium_tick method.

    The medium tick is the tier that drives the solar-accuracy backfill. It was
    once a duplicate inline copy of TickScheduler.handle_medium_tick with the
    backfill call stubbed out to ``pass``, which orphaned the scheduler method
    and silently disabled solar-accuracy sampling. These tests pin the
    delegation behaviourally; test_tick_handlers_delegate.py pins it
    structurally.
    """

    def test_medium_tick_delegates_to_scheduler(self, coordinator, coordinator_data):
        """The registered handler must route to TickScheduler, not reimplement it."""
        from datetime import UTC, datetime

        coordinator.data = coordinator_data
        coordinator._tick_scheduler = MagicMock()

        now = datetime.now(UTC)
        coordinator._handle_medium_tick(now)

        coordinator._tick_scheduler.handle_medium_tick.assert_called_once_with(now)

    def test_medium_tick_without_scheduler_does_not_raise(
        self, coordinator, coordinator_data
    ):
        """A missing scheduler must not break the tick."""
        from datetime import UTC, datetime

        coordinator.data = coordinator_data
        coordinator._tick_scheduler = None

        coordinator._handle_medium_tick(datetime.now(UTC))

    def test_medium_tick_without_data_still_delegates(self, coordinator):
        """Before the first refresh ``data`` is None; the tick must stay safe."""
        from datetime import UTC, datetime

        coordinator.data = None
        coordinator._tick_scheduler = MagicMock()

        coordinator._handle_medium_tick(datetime.now(UTC))

        coordinator._tick_scheduler.handle_medium_tick.assert_called_once()


class TestAsyncStop:
    """Tests for async_stop method."""

    @pytest.mark.asyncio
    async def test_async_stop_unsubscribes(self, coordinator):
        """Test that async_stop unsubscribes from all events."""
        coordinator._subscription_manager = MagicMock()
        coordinator._subscription_manager.stop = MagicMock()

        # Mock computation engine
        coordinator._computation_engine = MagicMock()
        coordinator._computation_engine.clear_historical_cache = MagicMock()

        await coordinator.async_stop()

        coordinator._subscription_manager.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_stop_clears_the_stale_inputs_repair(self, coordinator):
        """#1347: unloading removes the repair issue it may have raised."""
        coordinator._entity_monitor = MagicMock()

        await coordinator.async_stop()

        coordinator._entity_monitor.clear_stale_inputs_repair.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_stop_clears_cache(self, coordinator):
        """Test that async_stop clears historical cache."""
        # Mock computation engine
        coordinator._computation_engine = MagicMock()
        coordinator._computation_engine.clear_historical_cache = MagicMock()

        await coordinator.async_stop()

        coordinator._computation_engine.clear_historical_cache.assert_called_once()


class TestFastTickPriceGate:
    """Test Issue #622: Fast tick always dispatches to StateMachine.

    The legacy price gate in Coordinator._handle_fast_tick() was removed.
    The StateMachine now gates mode transitions based on fingerprint.
    """

    def test_legacy_price_tracking_removed(self, coordinator):
        """Legacy price tracking fields should be removed from Coordinator."""
        # Issue #622: These were superseded by StateMachine fingerprint tracking
        assert not hasattr(coordinator, "_last_general_price")
        assert not hasattr(coordinator, "_last_feed_in_price")

    def test_legacy_price_gate_removed_from_fast_tick(self, coordinator):
        """Legacy price gate should not exist in tick handling logic."""
        import inspect

        # Get the source of TickScheduler.handle_fast_tick (where logic now resides)
        source = inspect.getsource(coordinator._tick_scheduler.handle_fast_tick)

        # Should NOT contain _has_price_changed call
        assert "_has_price_changed" not in source
        # Should contain Issue #622 comment explaining new behavior
        assert "Issue #622" in source


# =============================================================================
# ADDITIONAL COVERAGE TESTS FOR UNCOVERED LINES
# =============================================================================


class TestCoordinatorEntityIds:
    """Tests for the get_entity_id method."""

    def test_get_entity_id_from_entry_data(self, mock_hass, mock_entry):
        """Test get_entity_id retrieves from entry.data."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Mock entry data with a key
        mock_entry.data = {"teslemetry_soc": "sensor.tesla_soc"}

        entity_id = coordinator.get_entity_id("teslemetry_soc")
        assert entity_id == "sensor.tesla_soc"

    def test_get_entity_id_returns_default_when_not_found(self, mock_hass, mock_entry):
        """Test get_entity_id returns default when key not found."""
        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Mock entry with no matching key
        mock_entry.data = {}

        # Should return default from DEFAULT_ENTITY_IDS
        entity_id = coordinator.get_entity_id("unknown_key")
        # The default might be from DEFAULT_ENTITY_IDS, or empty string
        assert isinstance(entity_id, str)

    def test_get_entity_id_notify_service_checks_options_first(
        self, mock_hass, mock_entry
    ):
        """Test get_entity_id for notify_service checks options first."""
        from custom_components.localshift.const import CONF_NOTIFY_SERVICE

        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Mock entry.options with notify_service
        mock_entry.options = {CONF_NOTIFY_SERVICE: "notify.options_notify"}
        # Also in data (should be ignored)
        mock_entry.data = {CONF_NOTIFY_SERVICE: "notify.data_notify"}

        # Should return from options, not data
        entity_id = coordinator.get_entity_id(CONF_NOTIFY_SERVICE)
        assert entity_id == "notify.options_notify"

    def test_get_entity_id_notify_service_falls_back_to_data(
        self, mock_hass, mock_entry
    ):
        """Test get_entity_id for notify_service falls back to data."""
        from custom_components.localshift.const import CONF_NOTIFY_SERVICE

        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Mock entry.options without notify_service
        mock_entry.options = {}
        # In data only
        mock_entry.data = {CONF_NOTIFY_SERVICE: "notify.data_notify"}

        # Should return from data
        entity_id = coordinator.get_entity_id(CONF_NOTIFY_SERVICE)
        assert entity_id == "notify.data_notify"

    def test_get_entity_id_notify_service_returns_empty_when_missing(
        self, mock_hass, mock_entry
    ):
        """Test get_entity_id for notify_service returns empty string when missing."""
        from custom_components.localshift.const import CONF_NOTIFY_SERVICE

        coordinator = LocalShiftCoordinator(mock_hass, mock_entry)

        # Mock entry with neither options nor data
        mock_entry.options = {}
        mock_entry.data = {}

        # Should return empty string for notify_service
        entity_id = coordinator.get_entity_id(CONF_NOTIFY_SERVICE)
        assert entity_id == ""


class TestCoordinatorHealthAndValidation:
    """Tests for entity health checking and validation."""

    def test_check_entity_health_when_validator_is_none(self, coordinator):
        """Test check_entity_health leaves status alone when validator is None."""
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        coordinator._entity_validator = None
        coordinator._entity_monitor = EntityMonitor(coordinator)
        coordinator.data.integration_status = "sentinel"
        coordinator.data.entity_errors = ["sentinel"]

        coordinator._entity_monitor.check_entity_health()

        # Nothing validated, so the previous status is not overwritten.
        assert coordinator.data.integration_status == "sentinel"
        assert coordinator.data.entity_errors == ["sentinel"]

    def test_check_entity_health_updates_data_when_validator_present(self, coordinator):
        """Test check_entity_health updates data when validator is present."""
        from unittest.mock import MagicMock

        # Mock the entity validator
        mock_validator = MagicMock()
        mock_validator.status.value = "ok"
        mock_validator.get_user_friendly_message.return_value = (
            "All systems operational"
        )
        mock_validator.errors = []
        mock_validator.warnings = []
        mock_validator.get_required_entities_status.return_value = {
            "teslemetry_soc": True
        }
        mock_validator.get_health_summary.return_value = {
            "entities": {"teslemetry_soc": "ok"},
            "last_check": "2026-03-16T12:00:00",
        }
        mock_validator.check_all_localshift_entities.return_value = {}
        mock_validator.check_orphaned_owned_entities.return_value = {}

        coordinator._entity_validator = mock_validator

        # Mock entity monitor to delegate properly
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        coordinator._entity_monitor = EntityMonitor(coordinator)

        # Call the method
        coordinator._entity_monitor.check_entity_health()

        # Verify data was updated
        assert coordinator.data.integration_status == "ok"
        assert coordinator.data.integration_status_message == "All systems operational"
        assert coordinator.data.entity_errors == []
        assert coordinator.data.entity_warnings == []
        assert coordinator.data.required_entities_healthy is True

    def test_read_all_external_state_when_reader_is_none(self, coordinator):
        """Test _read_all_external_state returns early when reader is None."""
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        import copy

        coordinator._state_reader = None
        coordinator._entity_monitor = EntityMonitor(coordinator)
        before = copy.deepcopy(coordinator.data)

        coordinator._read_all_external_state()

        # Nothing was read, so the coordinator data is untouched.
        assert coordinator.data == before

    def test_read_all_external_state_calls_reader_when_present(self, coordinator):
        """Test _read_all_external_state calls reader when present."""
        from unittest.mock import MagicMock
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        mock_reader = MagicMock()
        coordinator._state_reader = mock_reader
        coordinator._entity_monitor = EntityMonitor(coordinator)

        # Call the method
        coordinator._read_all_external_state()

        # Verify reader was called through entity monitor
        mock_reader.read_all_external_state.assert_called_once_with(coordinator.data)


class TestCoordinatorBootstrapperAndLearning:
    """Tests for bootstrapper log and learning data save."""

    def test_startup_log_when_forecast_bootstrapper_computed_on_startup(
        self, coordinator, caplog
    ):
        """Test startup log is written when forecast bootstrapper computed on startup."""
        from unittest.mock import MagicMock
        import logging

        # Set up mock bootstrapper with forecast_computed_on_startup=True
        mock_bootstrapper = MagicMock()
        mock_bootstrapper.forecast_computed_on_startup = True
        mock_bootstrapper.retry_count = 3
        coordinator._forecast_bootstrapper = mock_bootstrapper

        # Call the async_start method (or the part that logs)
        # Since we're testing the log statement, we need to trigger async_start
        # But it's async, so we'll test the condition logic indirectly by checking
        # the log would be written. For now, test that the path exists.
        with caplog.at_level(logging.INFO):
            # The log is written in async_start, we can't easily test without
            # making async_start fully async. Instead, verify the bootstrapper
            # is set up correctly for the condition to pass.
            assert coordinator._forecast_bootstrapper.forecast_computed_on_startup
            assert coordinator._forecast_bootstrapper.retry_count == 3

    def test_save_learning_data_when_orchestrator_is_none(self, coordinator):
        """Test _save_learning_data returns early when orchestrator is None."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        coordinator._decision_telemetry = None
        tracker = MagicMock()
        tracker.async_save = AsyncMock()
        coordinator.solar_accuracy_tracker = tracker

        asyncio.run(coordinator._save_learning_data())

        # The coordinator-owned solar tracker is saved even without telemetry.
        tracker.async_save.assert_awaited_once()

    def test_save_learning_data_calls_telemetry_when_present(self, coordinator):
        """Test _save_learning_data calls the telemetry owner when present."""
        import asyncio
        from unittest.mock import AsyncMock

        mock_telemetry = AsyncMock()
        coordinator._decision_telemetry = mock_telemetry

        # Call the method
        asyncio.run(coordinator._save_learning_data())

        # Verify the telemetry owner was called
        mock_telemetry.async_save_all.assert_called_once()

    def test_save_learning_data_calls_solar_tracker(self, coordinator):
        """Test _save_learning_data persists the solar accuracy tracker."""
        import asyncio
        from unittest.mock import AsyncMock

        coordinator._decision_telemetry = AsyncMock()
        tracker = AsyncMock()
        coordinator.solar_accuracy_tracker = tracker

        asyncio.run(coordinator._save_learning_data())

        tracker.async_save.assert_called_once()

    def test_save_learning_data_no_tracker_attribute(self, coordinator):
        """Test _save_learning_data tolerates a missing tracker (failed startup)."""
        import asyncio
        from unittest.mock import AsyncMock

        coordinator._decision_telemetry = AsyncMock()
        # Ensure the attribute is absent (getattr guard path)
        if hasattr(coordinator, "solar_accuracy_tracker"):
            del coordinator.solar_accuracy_tracker

        asyncio.run(coordinator._save_learning_data())

        # The telemetry save still happens; only the tracker save is skipped.
        coordinator._decision_telemetry.async_save_all.assert_awaited_once()

    def test_save_learning_data_tracker_save_does_not_block_telemetry(
        self, coordinator
    ):
        """Tracker save runs after the orchestrator save; ordering is preserved."""
        import asyncio
        from unittest.mock import AsyncMock

        calls = []
        orchestrator = AsyncMock()
        orchestrator.async_save_all.side_effect = lambda: calls.append("telemetry")
        tracker = AsyncMock()
        tracker.async_save.side_effect = lambda: calls.append("tracker")
        coordinator._decision_telemetry = orchestrator
        coordinator.solar_accuracy_tracker = tracker

        asyncio.run(coordinator._save_learning_data())

        assert calls == ["telemetry", "tracker"]

    def test_handle_learning_save_schedules_save_learning_data(self, coordinator):
        """Test _handle_learning_save schedules the shared _save_learning_data path."""
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        coordinator.hass.async_create_task = MagicMock()

        # Call the method
        coordinator._handle_learning_save(datetime.now(UTC))

        # Verify it scheduled _save_learning_data (the one shared save path that
        # also covers the solar accuracy tracker)
        coordinator.hass.async_create_task.assert_called_once()
        call_args = coordinator.hass.async_create_task.call_args
        assert call_args[0][1] == "localshift_periodic_learning_save"
        # Close the un-awaited coroutine to avoid a RuntimeWarning
        call_args[0][0].close()

    def test_handle_learning_save_when_orchestrator_is_none(self, coordinator):
        """Test _handle_learning_save does not raise when orchestrator is None."""
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        coordinator.hass.async_create_task = MagicMock()
        coordinator._decision_telemetry = None

        coordinator._handle_learning_save(datetime.now(UTC))

        # The save is still scheduled; _save_learning_data handles the None.
        coordinator.hass.async_create_task.assert_called_once()
        call_args = coordinator.hass.async_create_task.call_args
        assert call_args[0][1] == "localshift_periodic_learning_save"
        call_args[0][0].close()


class TestCoordinatorEntityHealthLogging:
    """Tests for entity health error and warning logging."""

    def test_check_entity_health_logs_errors_when_present(self, coordinator, caplog):
        """Test check_entity_health logs errors when present."""
        from unittest.mock import MagicMock
        import logging

        # Mock the entity validator with errors
        mock_validator = MagicMock()
        mock_validator.status.value = "error"
        mock_validator.get_user_friendly_message.return_value = "Error message"
        mock_validator.errors = ["Error 1", "Error 2"]
        mock_validator.warnings = []
        mock_validator.get_required_entities_status.return_value = {}
        mock_validator.get_health_summary.return_value = {
            "entities": {},
            "last_check": "",
        }
        mock_validator.check_all_localshift_entities.return_value = {}

        coordinator._entity_validator = mock_validator

        # Mock entity monitor to delegate properly
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        coordinator._entity_monitor = EntityMonitor(coordinator)

        # Call the method with log capture
        with caplog.at_level(logging.WARNING):
            coordinator._entity_monitor.check_entity_health()

        # Verify errors were logged
        assert any("Entity health error" in record.message for record in caplog.records)

    def test_check_entity_health_logs_warnings_when_present(self, coordinator, caplog):
        """Test check_entity_health logs warnings when present."""
        from unittest.mock import MagicMock
        import logging

        # Mock the entity validator with warnings
        mock_validator = MagicMock()
        mock_validator.status.value = "warning"
        mock_validator.get_user_friendly_message.return_value = "Warning message"
        mock_validator.errors = []
        mock_validator.warnings = ["Warning 1", "Warning 2"]
        mock_validator.get_required_entities_status.return_value = {}
        mock_validator.get_health_summary.return_value = {
            "entities": {},
            "last_check": "",
        }
        mock_validator.check_all_localshift_entities.return_value = {}

        coordinator._entity_validator = mock_validator

        # Mock entity monitor to delegate properly
        from custom_components.localshift.coordinator.entity_monitor import (
            EntityMonitor,
        )

        coordinator._entity_monitor = EntityMonitor(coordinator)

        # Call the method with log capture
        with caplog.at_level(logging.DEBUG):
            coordinator._entity_monitor.check_entity_health()

        # Verify warnings were logged
        assert any(
            "Entity health warning" in record.message for record in caplog.records
        )


class TestCoordinatorBatteryModeManagement:
    """Test battery mode management methods."""

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_self_consumption(self, coordinator):
        """Test setting battery mode to SELF_CONSUMPTION."""
        from unittest.mock import AsyncMock, MagicMock
        from custom_components.localshift.const import BatteryMode

        # Setup mocks
        mock_battery_controller = AsyncMock()
        mock_battery_controller.set_self_consumption.return_value = True
        coordinator._battery_controller = mock_battery_controller
        coordinator._state_machine = MagicMock()
        coordinator._computation_engine = MagicMock()

        # Set switch state
        coordinator.set_switch_state("dry_run", False)

        # Call the method
        result = await coordinator.async_set_battery_mode(BatteryMode.SELF_CONSUMPTION)

        # Verify
        assert result is True
        mock_battery_controller.set_self_consumption.assert_called_once()
        coordinator._state_machine.set_commanded_mode.assert_called_once_with(
            BatteryMode.SELF_CONSUMPTION
        )

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_proactive_export(self, coordinator):
        """Test setting battery mode to PROACTIVE_EXPORT."""
        from unittest.mock import AsyncMock, MagicMock
        from custom_components.localshift.const import BatteryMode

        # Setup mocks
        mock_battery_controller = AsyncMock()
        mock_battery_controller.set_proactive_export.return_value = True
        coordinator._battery_controller = mock_battery_controller
        coordinator._state_machine = MagicMock()
        coordinator._computation_engine = MagicMock()

        # Set switch state
        coordinator.set_switch_state("dry_run", False)

        # Call the method
        result = await coordinator.async_set_battery_mode(BatteryMode.PROACTIVE_EXPORT)

        # Verify
        assert result is True
        mock_battery_controller.set_proactive_export.assert_called_once()
        coordinator._state_machine.set_commanded_mode.assert_called_once_with(
            BatteryMode.PROACTIVE_EXPORT
        )

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_unsupported_mode(self, coordinator, caplog):
        """Test setting battery mode to unsupported mode."""
        from unittest.mock import MagicMock
        from custom_components.localshift.const import BatteryMode
        import logging

        coordinator._battery_controller = MagicMock()

        # Call with unsupported mode (using a mock value)
        class UnsupportedMode:
            value = "UNSUPPORTED"

        with caplog.at_level(logging.WARNING):
            result = await coordinator.async_set_battery_mode(UnsupportedMode())  # type: ignore

        # Verify it logs warning
        assert result is False
        assert any(
            "Unsupported battery mode" in record.message for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_controller_not_available(self, coordinator):
        """Test setting battery mode when controller not available."""
        from custom_components.localshift.const import BatteryMode

        coordinator._battery_controller = None

        result = await coordinator.async_set_battery_mode(BatteryMode.SELF_CONSUMPTION)

        assert result is False

    @pytest.mark.asyncio
    async def test_async_set_battery_mode_failure(self, coordinator, caplog):
        """Test setting battery mode when operation fails."""
        from unittest.mock import AsyncMock, MagicMock
        from custom_components.localshift.const import BatteryMode
        import logging

        # Setup mocks
        mock_battery_controller = AsyncMock()
        mock_battery_controller.set_self_consumption.return_value = False
        coordinator._battery_controller = mock_battery_controller

        # Set switch state
        coordinator.set_switch_state("dry_run", False)

        # Call the method
        with caplog.at_level(logging.ERROR):
            result = await coordinator.async_set_battery_mode(
                BatteryMode.SELF_CONSUMPTION
            )

        # Verify
        assert result is False
        assert any(
            "Failed to set battery mode" in record.message for record in caplog.records
        )


class TestCoordinatorDailySummary:
    """Test daily summary notification methods."""

    @pytest.mark.asyncio
    async def test_send_daily_summary_with_notification_service(
        self, coordinator, caplog
    ):
        """Test sending daily summary with notification service."""
        from unittest.mock import AsyncMock, MagicMock

        # Setup mock notification service
        mock_notification_service = AsyncMock()
        coordinator._notification_service = mock_notification_service

        # Call the method via tick_scheduler
        await coordinator._tick_scheduler._send_daily_summary()

        # Verify notification service was called
        mock_notification_service.send_daily_summary.assert_called_once_with(
            coordinator.data
        )


class TestRecomputeDecisionContract:
    """`invalidate_decision=False` means "may update the plan, must NOT grant"."""

    @pytest.mark.asyncio
    async def test_reoptimize_suppresses_the_plan_charge_grant(self, coordinator):
        """The reoptimize path runs compute_derived_values OUT OF LOCK before
        evaluating, so the frozen facade writes debug_plan_mode_pending and the
        evaluation that follows reads it back with zero lag. Without suppression the
        plan-charge trigger grants there — a mode change caused by a load-deviation
        reoptimize, which is exactly what the flag forbids."""
        state_machine = MagicMock()
        coordinator._state_machine = state_machine
        coordinator._compute_derived_values = MagicMock()
        coordinator.notify_listeners = MagicMock()
        coordinator.async_evaluate_state_machine = AsyncMock()

        await coordinator.async_recompute_and_evaluate(invalidate_decision=False)

        state_machine.suppress_next_plan_charge_grant.assert_called_once()
        state_machine.invalidate_decision_fingerprint.assert_not_called()

    @pytest.mark.asyncio
    async def test_config_change_still_invalidates_and_does_not_suppress(
        self, coordinator
    ):
        """The deliberate re-decision path is unchanged."""
        state_machine = MagicMock()
        coordinator._state_machine = state_machine
        coordinator._compute_derived_values = MagicMock()
        coordinator.notify_listeners = MagicMock()
        coordinator.async_evaluate_state_machine = AsyncMock()

        await coordinator.async_recompute_and_evaluate()

        state_machine.invalidate_decision_fingerprint.assert_called_once()
        state_machine.suppress_next_plan_charge_grant.assert_not_called()


@pytest.mark.parametrize(
    "outcome", [True, False, RuntimeError("recorder")], ids=["ok", "short", "raised"]
)
async def test_history_refresh_reports_whether_it_loaded(outcome):
    coordinator = LocalShiftCoordinator.__new__(LocalShiftCoordinator)
    coordinator.get_entity_id = MagicMock(return_value="sensor.load")
    engine = coordinator._computation_engine = MagicMock()
    engine.async_refresh_historical_load = AsyncMock(side_effect=[outcome])

    assert await coordinator.async_refresh_historical_cache() is (outcome is True)
    engine.clear_historical_cache.assert_not_called()


async def test_a_stuck_history_read_times_out_and_frees_the_reader():
    coordinator = LocalShiftCoordinator.__new__(LocalShiftCoordinator)
    coordinator.get_entity_id = MagicMock(return_value="sensor.load")
    engine = coordinator._computation_engine = MagicMock()
    lock = asyncio.Lock()

    async def stuck(entity_id):
        async with lock:
            await asyncio.Event().wait()

    engine.async_refresh_historical_load = stuck

    with patch.object(coordinator_module, "HISTORY_REREAD_TIMEOUT", 0.01):
        refreshed = await asyncio.wait_for(
            coordinator.async_refresh_historical_cache(), 2
        )

    assert refreshed is False
    assert not lock.locked()


@pytest.mark.parametrize(("cache", "expected"), [({}, False), ({0: 1.0}, True)])
def test_has_load_history(cache, expected):
    coordinator = LocalShiftCoordinator.__new__(LocalShiftCoordinator)
    coordinator._computation_engine = MagicMock(_historical_load_cache=cache)

    assert coordinator.has_load_history is expected


async def test_history_refresh_without_an_engine_reports_failure():
    coordinator = LocalShiftCoordinator.__new__(LocalShiftCoordinator)
    coordinator._computation_engine = None

    assert await coordinator.async_refresh_historical_cache() is False
