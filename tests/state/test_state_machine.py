"""Unit tests for State Machine.

Tests for battery mode transitions, debounce timers, health checks,
and error handling as specified in backlog-crit-002.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import (
    BACKUP_RESERVE_MAX_VALID,
    CONF_BATTERY_TARGET,
    CONF_MINIMUM_TARGET_SOC,
    DEFAULT_BATTERY_TARGET,
    DEFAULT_MINIMUM_TARGET_SOC,
    GRID_CHARGING_UNATTENDED_ALERT_SECONDS,
    TESLEMETRY_EXPORT_BATTERY_OK,
    TESLEMETRY_EXPORT_PV_ONLY,
    BatteryMode,
)
from custom_components.localshift.state.machine import StateMachine


def dt_aware(year, month, day, hour, minute=0, second=0):
    """Create a timezone-aware datetime in Australia/Sydney timezone."""
    return datetime(
        year, month, day, hour, minute, second, tzinfo=timezone(timedelta(hours=11))
    )


class TestTeslaOverrideDetection:
    """Test Tesla override detection."""

    @pytest.fixture
    def state_machine(
        self, mock_battery_controller, mock_notification_service, mock_entity_validator
    ):
        return StateMachine(
            mock_battery_controller,
            mock_notification_service,
            lambda key: True,
            lambda key, default=None: default,
            mock_entity_validator,
        )

    @pytest.mark.asyncio
    async def test_detect_tesla_override_not_detected(
        self, state_machine, coordinator_data
    ):
        """Test Tesla override not detected when not in override state."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 10
        now = dt_aware(2026, 3, 1, 10, 0, 0)
        result = state_machine._detect_tesla_override(coordinator_data, now)
        assert result is False

    @pytest.mark.asyncio
    async def test_detect_tesla_override_detected(
        self, state_machine, coordinator_data
    ):
        """Signature + signals unavailable + not self-inflicted -> override."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        now = dt_aware(2026, 3, 1, 10, 0, 0)
        result = state_machine._detect_tesla_override(coordinator_data, now)
        assert result is True

    @pytest.mark.asyncio
    async def test_detect_tesla_override_tolerance(
        self, state_machine, coordinator_data
    ):
        """Test Tesla override detection within tolerance."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.5
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        now = dt_aware(2026, 3, 1, 10, 0, 0)
        result = state_machine._detect_tesla_override(coordinator_data, now)
        assert result is True

    @pytest.mark.asyncio
    async def test_detect_tesla_override_grid_services_on(
        self, state_machine, coordinator_data
    ):
        """Signature + grid services ON -> override even if self-inflicted."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = True
        now = dt_aware(2026, 3, 1, 10, 0, 0)
        # Recent own transition would otherwise mark this self-inflicted.
        state_machine._last_successful_transition = now - timedelta(seconds=10)
        assert state_machine._detect_tesla_override(coordinator_data, now) is True

    @pytest.mark.asyncio
    async def test_detect_tesla_override_storm_watch_on(
        self, state_machine, coordinator_data
    ):
        """Signature + storm watch ON (grid services off) -> override."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = True
        now = dt_aware(2026, 3, 1, 10, 0, 0)
        assert state_machine._detect_tesla_override(coordinator_data, now) is True

    @pytest.mark.asyncio
    async def test_detect_tesla_override_signals_off_is_drift(
        self, state_machine, coordinator_data
    ):
        """Incident regression: signature + both signals OFF + recent own
        transition -> NOT an override (reverted reserve write, not a Tesla event)."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        now = dt_aware(2026, 3, 1, 15, 0, 0)
        state_machine._last_successful_transition = now - timedelta(seconds=10)
        assert state_machine._detect_tesla_override(coordinator_data, now) is False

    @pytest.mark.asyncio
    async def test_detect_tesla_override_unknown_recent_self_command(
        self, state_machine, coordinator_data
    ):
        """Signals unavailable + own transition within grace -> self-inflicted -> no override."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        now = dt_aware(2026, 3, 1, 15, 0, 0)
        state_machine._last_successful_transition = now - timedelta(minutes=5)
        assert state_machine._detect_tesla_override(coordinator_data, now) is False
        # ...but once the grace window passes, the legacy heuristic fires.
        state_machine._last_successful_transition = now - timedelta(minutes=20)
        assert state_machine._detect_tesla_override(coordinator_data, now) is True

    @pytest.mark.asyncio
    async def test_detect_tesla_override_unknown_hold_reserve_self_inflicted(
        self, state_machine, coordinator_data
    ):
        """Signals unavailable + commanded mode expects reserve≈80 -> no override."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        now = dt_aware(2026, 3, 1, 15, 0, 0)
        state_machine._commanded_mode = BatteryMode.HOLD
        state_machine._self_consumption_reserve = 80.0
        assert state_machine._detect_tesla_override(coordinator_data, now) is False

    @pytest.mark.asyncio
    async def test_detect_tesla_override_no_signature(
        self, state_machine, coordinator_data
    ):
        """Grid-charging (op=backup, reserve=80) never matches the signature."""
        coordinator_data.operation_mode = "backup"
        coordinator_data.backup_reserve = 80
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        now = dt_aware(2026, 3, 1, 15, 0, 0)
        assert state_machine._detect_tesla_override(coordinator_data, now) is False

    @pytest.mark.asyncio
    async def test_is_tesla_override_active(self, state_machine):
        """Test checking if Tesla override is active."""
        assert state_machine.is_tesla_override_active() is False


@pytest.fixture
def mock_battery_controller():
    """Create a mock BatteryController."""
    controller = MagicMock()
    controller.set_self_consumption = AsyncMock(return_value=True)
    controller.set_force_charge = AsyncMock(return_value=True)
    controller.set_boost_charge = AsyncMock(return_value=True)
    controller.set_force_discharge = AsyncMock(return_value=True)
    controller.set_proactive_export = AsyncMock(return_value=True)
    controller.verify_current_state = AsyncMock(return_value=True)
    return controller


@pytest.fixture
def mock_notification_service():
    """Create a mock NotificationService."""
    service = MagicMock()
    service.send_transition_notification = AsyncMock()
    service.send_transition_failed_notification = AsyncMock()
    service.send_health_correction_notification = AsyncMock()
    service.send_manual_override_timeout_notification = AsyncMock()
    service.send_automation_disabled_notification = AsyncMock()
    service.send_tesla_override_notification = AsyncMock()
    return service


@pytest.fixture
def mock_get_switch_state():
    """Mock function to get switch states."""

    def _get_switch_state(key):
        switch_states = {
            "automation_enabled": True,
            "dry_run": False,
            "spike_discharge_enabled": True,
            "demand_window_block": False,
            "manual_override": False,
        }
        return switch_states.get(key, False)

    return _get_switch_state


@pytest.fixture
def mock_get_option():
    """Mock function to get configuration options."""

    def _get_option(key, default):
        options = {
            "manual_override_timeout": 24.0,
        }
        return options.get(key, default)

    return _get_option


@pytest.fixture
def mock_entity_validator():
    """Create a mock EntityValidator."""
    from custom_components.localshift.utils.validation import IntegrationStatus

    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    validator.errors = []
    validator.warnings = []
    return validator


@pytest.fixture
def state_machine(
    mock_battery_controller,
    mock_notification_service,
    mock_get_switch_state,
    mock_get_option,
    mock_entity_validator,
):
    """Create a StateMachine instance."""
    return StateMachine(
        mock_battery_controller,
        mock_notification_service,
        mock_get_switch_state,
        mock_get_option,
        mock_entity_validator,
    )


@pytest.fixture
def coordinator_data():
    """Create basic CoordinatorData for state machine tests."""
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
    data.force_charge_active = False
    data.boost_charge_active = False
    data.force_discharge_active = False
    data.decision_log = []
    # Issue #349: Mark automation as ready for tests
    data.automation_ready = True
    return data


class TestModeConfig:
    """Test ModeConfig generation for each mode."""

    def test_get_mode_config_self_consumption(self, state_machine, coordinator_data):
        """SELF_CONSUMPTION uses a 10% reserve."""
        config = state_machine._get_mode_config(
            BatteryMode.SELF_CONSUMPTION, coordinator_data
        )

        assert config.operation_mode == "self_consumption"
        assert config.backup_reserve == 10.0
        assert config.export_mode == TESLEMETRY_EXPORT_PV_ONLY
        assert config.grid_charging_allowed is False
        assert config.self_consumption_reserve == 10.0
        assert config.grid_charging_reserve is None
        assert config.proactive_export_reserve is None

    def test_get_mode_config_demand_block(self, state_machine, coordinator_data):
        """DEMAND_BLOCK mirrors self consumption settings."""
        config = state_machine._get_mode_config(
            BatteryMode.DEMAND_BLOCK, coordinator_data
        )

        assert config.operation_mode == "self_consumption"
        assert config.backup_reserve == 10.0
        assert config.self_consumption_reserve == 10.0

    def test_get_mode_config_grid_charging_clamps_reserve(
        self, state_machine, coordinator_data
    ):
        """GRID_CHARGING clamps reserve for 81-99% targets."""

        def _get_option(key, default):
            if key == CONF_BATTERY_TARGET:
                return 85
            return default

        state_machine._get_option = _get_option

        config = state_machine._get_mode_config(
            BatteryMode.GRID_CHARGING, coordinator_data
        )

        assert config.operation_mode == "backup"
        assert config.backup_reserve == BACKUP_RESERVE_MAX_VALID
        assert config.export_mode == TESLEMETRY_EXPORT_PV_ONLY
        assert config.grid_charging_allowed is True
        assert config.grid_charging_reserve == BACKUP_RESERVE_MAX_VALID

    def test_get_mode_config_grid_charging_low_target_uses_target_directly(
        self, state_machine, coordinator_data
    ):
        """GRID_CHARGING with a target at/below BACKUP_RESERVE_MAX_VALID uses
        the target itself, unclamped."""

        def _get_option(key, default):
            if key == CONF_BATTERY_TARGET:
                return 50
            return default

        state_machine._get_option = _get_option

        config = state_machine._get_mode_config(
            BatteryMode.GRID_CHARGING, coordinator_data
        )

        assert config.backup_reserve == 50
        assert config.grid_charging_reserve == 50

    def test_get_mode_config_grid_charging_full_target_uses_100_reserve(
        self, state_machine, coordinator_data
    ):
        """GRID_CHARGING with a target >= 100 uses reserve 100 directly."""

        def _get_option(key, default):
            if key == CONF_BATTERY_TARGET:
                return 100
            return default

        state_machine._get_option = _get_option

        config = state_machine._get_mode_config(
            BatteryMode.GRID_CHARGING, coordinator_data
        )

        assert config.backup_reserve == 100
        assert config.grid_charging_reserve == 100

    def test_get_mode_config_grid_charging_default_target(
        self, state_machine, coordinator_data
    ):
        """GRID_CHARGING uses default target when option missing."""
        config = state_machine._get_mode_config(
            BatteryMode.GRID_CHARGING, coordinator_data
        )

        assert config.operation_mode == "backup"
        assert config.backup_reserve in (
            DEFAULT_BATTERY_TARGET,
            BACKUP_RESERVE_MAX_VALID,
        )

    def test_get_mode_config_boost_charging(self, state_machine, coordinator_data):
        """BOOST_CHARGING sets autonomous + full reserve."""
        config = state_machine._get_mode_config(
            BatteryMode.BOOST_CHARGING, coordinator_data
        )

        assert config.operation_mode == "autonomous"
        assert config.backup_reserve == 100.0
        assert config.grid_charging_allowed is True

    def test_get_mode_config_spike_discharge_conservative(
        self, state_machine, coordinator_data
    ):
        """SPIKE_DISCHARGE uses spike_reserve_soc in conservative mode."""
        coordinator_data.spike_in_conservative_mode = True
        coordinator_data.spike_reserve_soc = 15.0

        config = state_machine._get_mode_config(
            BatteryMode.SPIKE_DISCHARGE, coordinator_data
        )

        assert config.operation_mode == "autonomous"
        assert config.backup_reserve == 15.0
        assert config.export_mode == TESLEMETRY_EXPORT_BATTERY_OK

    def test_get_mode_config_spike_discharge_conservative_reserve_tracked(
        self, state_machine, coordinator_data
    ):
        """Issue #972: the conservative spike reserve is tracked in ModeConfig.

        The health check compares hardware reserve against this value; without
        it the expectation falls back to the hardcoded 10 and every conservative
        spike (typically 20-60) mismatches every tick.
        """
        coordinator_data.spike_in_conservative_mode = True
        coordinator_data.spike_reserve_soc = 45.0

        config = state_machine._get_mode_config(
            BatteryMode.SPIKE_DISCHARGE, coordinator_data
        )

        assert config.spike_discharge_reserve == 45.0

    def test_get_mode_config_spike_discharge_tracks_minimum_target_reserve(
        self, state_machine, coordinator_data
    ):
        """Issue #972: the non-conservative fallback is tracked too, so the
        health-check expectation always matches the value that was written."""
        coordinator_data.spike_in_conservative_mode = False

        config = state_machine._get_mode_config(
            BatteryMode.SPIKE_DISCHARGE, coordinator_data
        )

        assert config.spike_discharge_reserve == DEFAULT_MINIMUM_TARGET_SOC

    def test_get_mode_config_spike_discharge_default_minimum(
        self, state_machine, coordinator_data
    ):
        """SPIKE_DISCHARGE uses minimum_target_soc when not conservative."""

        def _get_option(key, default):
            if key == "minimum_target_soc":
                return 12.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.spike_in_conservative_mode = False

        config = state_machine._get_mode_config(
            BatteryMode.SPIKE_DISCHARGE, coordinator_data
        )

        assert config.backup_reserve == 12.0

    def test_get_mode_config_spike_discharge_default_minimum_target_soc_default(
        self, state_machine, coordinator_data
    ):
        """Issue #972: with no configured option the reserve defaults to
        DEFAULT_MINIMUM_TARGET_SOC (20) — matching the actuator's
        _get_minimum_target_soc — not the old hardcoded 10.0."""
        coordinator_data.spike_in_conservative_mode = False

        config = state_machine._get_mode_config(
            BatteryMode.SPIKE_DISCHARGE, coordinator_data
        )

        assert config.backup_reserve == float(DEFAULT_MINIMUM_TARGET_SOC)

    def test_get_mode_config_proactive_export(self, state_machine, coordinator_data):
        """PROACTIVE_EXPORT uses dynamic reserve based on SOC."""
        coordinator_data.soc = 50.0

        config = state_machine._get_mode_config(
            BatteryMode.PROACTIVE_EXPORT, coordinator_data
        )

        assert config.operation_mode == "autonomous"
        assert config.backup_reserve == 45.0
        assert config.export_mode == TESLEMETRY_EXPORT_BATTERY_OK
        assert config.proactive_export_reserve == 45.0

    def test_get_mode_config_proactive_export_minimum(
        self, state_machine, coordinator_data
    ):
        """PROACTIVE_EXPORT reserve floors at minimum_target_soc (Issue #974).

        The old absolute floor of 4 let a SOC between minimum_target_soc and
        minimum_target_soc+5 command a reserve below the configured floor.
        With the stock mock_get_option (returns the caller's default), the
        floor is DEFAULT_MINIMUM_TARGET_SOC (20).
        """
        coordinator_data.soc = 6.0

        config = state_machine._get_mode_config(
            BatteryMode.PROACTIVE_EXPORT, coordinator_data
        )

        assert config.backup_reserve == DEFAULT_MINIMUM_TARGET_SOC
        assert config.proactive_export_reserve == DEFAULT_MINIMUM_TARGET_SOC

    def test_get_mode_config_proactive_export_floors_at_minimum_target(
        self, state_machine, coordinator_data
    ):
        """Issue #974: SOC 22 with minimum_target_soc 20 -> reserve 20.

        max(4, 22-5)=17 would have driven the hardware to 17% against a
        modelled floor of 20.
        """

        def _get_option(key, default):
            if key == CONF_MINIMUM_TARGET_SOC:
                return 20.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.soc = 22.0

        config = state_machine._get_mode_config(
            BatteryMode.PROACTIVE_EXPORT, coordinator_data
        )

        assert config.backup_reserve == 20.0
        assert config.proactive_export_reserve == 20.0

    def test_get_mode_config_proactive_export_buffer_above_floor(
        self, state_machine, coordinator_data
    ):
        """Issue #974 non-regression: above the floor the SOC-5 buffer still applies."""

        def _get_option(key, default):
            if key == CONF_MINIMUM_TARGET_SOC:
                return 20.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.soc = 26.0

        config = state_machine._get_mode_config(
            BatteryMode.PROACTIVE_EXPORT, coordinator_data
        )

        assert config.backup_reserve == 21.0

    def test_get_mode_config_hold(self, state_machine, coordinator_data):
        """HOLD preserves current SOC via elevated reserve."""

        def _get_option(key, default):
            if key == "minimum_target_soc":
                return 10.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.soc = 60.0
        # Issue #559: mock read_fresh_soc to return the same as cached SOC
        state_machine._battery_controller.read_fresh_soc = MagicMock(return_value=60.0)

        config = state_machine._get_mode_config(BatteryMode.HOLD, coordinator_data)

        assert config.operation_mode == "self_consumption"
        assert config.backup_reserve == 60.0
        assert config.self_consumption_reserve == 60.0

    def test_get_mode_config_hold_respects_minimum_soc(
        self, state_machine, coordinator_data
    ):
        """HOLD respects minimum_target_soc if higher than SOC."""

        def _get_option(key, default):
            if key == "minimum_target_soc":
                return 15.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.soc = 8.0
        # Issue #559: mock read_fresh_soc to return the same as cached SOC
        state_machine._battery_controller.read_fresh_soc = MagicMock(return_value=8.0)

        config = state_machine._get_mode_config(BatteryMode.HOLD, coordinator_data)

        assert config.backup_reserve == 15.0
        assert config.self_consumption_reserve == 15.0

    def test_get_mode_config_hold_default_minimum_target_soc(
        self, state_machine, coordinator_data
    ):
        """Issue #972: HOLD defaults to DEFAULT_MINIMUM_TARGET_SOC (20) when the
        option is unconfigured — not the old hardcoded 10.0 — matching the
        actuator's _get_minimum_target_soc."""
        coordinator_data.soc = 60.0
        state_machine._battery_controller.read_fresh_soc = MagicMock(return_value=8.0)

        config = state_machine._get_mode_config(BatteryMode.HOLD, coordinator_data)

        # Fresh SOC (8) is below the default floor (20) -> floor wins.
        assert config.backup_reserve == float(DEFAULT_MINIMUM_TARGET_SOC)
        assert config.self_consumption_reserve == float(DEFAULT_MINIMUM_TARGET_SOC)

    def test_get_mode_config_hold_falls_back_to_cached_soc_when_fresh_read_fails(
        self, state_machine, coordinator_data
    ):
        """HOLD falls back to cached SOC (with a warning) when the fresh SOC
        read fails (returns None)."""

        def _get_option(key, default):
            if key == "minimum_target_soc":
                return 10.0
            return default

        state_machine._get_option = _get_option
        coordinator_data.soc = 60.0
        state_machine._battery_controller.read_fresh_soc = MagicMock(return_value=None)

        config = state_machine._get_mode_config(BatteryMode.HOLD, coordinator_data)

        assert config.backup_reserve == 60.0
        assert config.self_consumption_reserve == 60.0

    def test_get_mode_config_manual_returns_none(self, state_machine, coordinator_data):
        """MANUAL mode returns None (no config)."""
        config = state_machine._get_mode_config(BatteryMode.MANUAL, coordinator_data)

        assert config is None


# =============================================================================
# DEBOUNCE TESTS
# =============================================================================


class TestDebounceTimers:
    """Tests for debounce timer logic per backlog-crit-002."""

    def test_immediate_debounce_for_spike_discharge(self, state_machine):
        """Spike discharge should have immediate (0) debounce."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.SPIKE_DISCHARGE
        )
        assert debounce == timedelta(0)

    def test_immediate_debounce_for_demand_block(self, state_machine):
        """Demand block should have immediate (0) debounce."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.DEMAND_BLOCK
        )
        assert debounce == timedelta(0)

    def test_immediate_debounce_for_manual(self, state_machine):
        """Manual mode should have immediate (0) debounce."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.MANUAL
        )
        assert debounce == timedelta(0)

    def test_immediate_debounce_leaving_spike_discharge(self, state_machine):
        """Leaving spike discharge should be immediate."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SPIKE_DISCHARGE, BatteryMode.SELF_CONSUMPTION
        )
        assert debounce == timedelta(0)

    def test_immediate_debounce_leaving_demand_block(self, state_machine):
        """Leaving demand block should be immediate."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.DEMAND_BLOCK, BatteryMode.SELF_CONSUMPTION
        )
        assert debounce == timedelta(0)

    def test_proactive_export_has_debounce(self, state_machine):
        """PROACTIVE_EXPORT should have 2-minute debounce (backlog-high-021)."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.PROACTIVE_EXPORT
        )
        assert debounce == timedelta(minutes=2)

    def test_leaving_proactive_export_is_immediate(self, state_machine):
        """Leaving PROACTIVE_EXPORT should be immediate."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.PROACTIVE_EXPORT, BatteryMode.SELF_CONSUMPTION
        )
        assert debounce == timedelta(0)

    def test_grid_charging_has_immediate_debounce(self, state_machine):
        """Grid charging should have immediate debounce (hysteresis prevents oscillation)."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.GRID_CHARGING
        )
        assert debounce == timedelta(0)

    def test_boost_charging_has_immediate_debounce(self, state_machine):
        """Boost charging should have immediate debounce (hysteresis prevents oscillation)."""
        debounce = state_machine.get_debounce_for_transition(
            BatteryMode.SELF_CONSUMPTION, BatteryMode.BOOST_CHARGING
        )
        assert debounce == timedelta(0)


# =============================================================================
# HARDWARE MODE INFERENCE TESTS
# =============================================================================


class TestHardwareModeInference:
    """Tests for inferring current hardware mode from state."""

    def test_infer_self_consumption(self, state_machine, coordinator_data):
        """Should infer SELF_CONSUMPTION when no special flags active."""
        coordinator_data.force_charge_active = False
        coordinator_data.boost_charge_active = False
        coordinator_data.force_discharge_active = False

        mode = state_machine.infer_current_hardware_mode(coordinator_data)
        assert mode == BatteryMode.SELF_CONSUMPTION

    def test_infer_grid_charging(self, state_machine, coordinator_data):
        """Should infer GRID_CHARGING when force_charge_active."""
        coordinator_data.force_charge_active = True
        coordinator_data.boost_charge_active = False
        coordinator_data.force_discharge_active = False

        mode = state_machine.infer_current_hardware_mode(coordinator_data)
        assert mode == BatteryMode.GRID_CHARGING

    def test_infer_boost_charging(self, state_machine, coordinator_data):
        """Should infer BOOST_CHARGING when boost_charge_active."""
        coordinator_data.force_charge_active = False
        coordinator_data.boost_charge_active = True
        coordinator_data.force_discharge_active = False

        mode = state_machine.infer_current_hardware_mode(coordinator_data)
        assert mode == BatteryMode.BOOST_CHARGING

    def test_infer_spike_discharge(self, state_machine, coordinator_data):
        """Should infer SPIKE_DISCHARGE when force_discharge_active."""
        coordinator_data.force_charge_active = False
        coordinator_data.boost_charge_active = False
        coordinator_data.force_discharge_active = True

        mode = state_machine.infer_current_hardware_mode(coordinator_data)
        assert mode == BatteryMode.SPIKE_DISCHARGE

    def test_infer_spike_discharge_takes_priority(
        self, state_machine, coordinator_data
    ):
        """Spike discharge should take priority over other modes."""
        coordinator_data.force_charge_active = True
        coordinator_data.boost_charge_active = True
        coordinator_data.force_discharge_active = True

        mode = state_machine.infer_current_hardware_mode(coordinator_data)
        assert mode == BatteryMode.SPIKE_DISCHARGE


# =============================================================================
# EXPECTED STATE FOR MODE TESTS
# =============================================================================


class TestExpectedStateForMode:
    """Tests for _get_expected_state_for_mode health check logic."""

    def test_self_consumption_expected_state(self, state_machine):
        """SELF_CONSUMPTION should expect pv_only export mode."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.SELF_CONSUMPTION
        )
        assert op == "self_consumption"
        assert reserve == 10
        assert export == TESLEMETRY_EXPORT_PV_ONLY
        assert grid_charging == False

    def test_demand_block_expected_state(self, state_machine):
        """DEMAND_BLOCK should expect pv_only export mode."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.DEMAND_BLOCK
        )
        assert op == "self_consumption"
        assert reserve == 10
        assert export == TESLEMETRY_EXPORT_PV_ONLY
        assert grid_charging == False

    def test_grid_charging_expected_state(self, state_machine):
        """GRID_CHARGING should expect backup mode with dynamic reserve.

        Grid charging uses backup mode for 3.3 kW charging.
        Reserve is clamped for Tesla firmware compatibility (81-99% → 80).
        The actual reserve is tracked in _grid_charging_reserve.
        Grid charging must be enabled for this mode.
        """
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.GRID_CHARGING
        )
        assert op == "backup"
        assert reserve == -1  # Dynamic, tracked in _grid_charging_reserve
        assert export == TESLEMETRY_EXPORT_PV_ONLY
        assert grid_charging == True

    def test_boost_charging_expected_state(self, state_machine):
        """BOOST_CHARGING should expect 100% reserve and grid charging enabled."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.BOOST_CHARGING
        )
        assert op == "autonomous"
        assert reserve == 100
        assert export == TESLEMETRY_EXPORT_PV_ONLY
        assert grid_charging == True

    def test_spike_discharge_expected_state(self, state_machine):
        """SPIKE_DISCHARGE should expect battery_ok export mode."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.SPIKE_DISCHARGE
        )
        assert op == "autonomous"
        assert reserve == 10
        assert export == TESLEMETRY_EXPORT_BATTERY_OK
        assert grid_charging == False

    def test_proactive_export_expected_state(self, state_machine):
        """PROACTIVE_EXPORT should expect battery_ok export mode (backlog-high-020)."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.PROACTIVE_EXPORT
        )
        assert op == "autonomous"
        assert reserve == 10  # Default for health check, actual is dynamic
        assert export == TESLEMETRY_EXPORT_BATTERY_OK
        assert grid_charging == False

    def test_manual_expected_state_empty(self, state_machine):
        """MANUAL mode should return empty expected state (skip validation)."""
        op, reserve, export, grid_charging = state_machine._get_expected_state_for_mode(
            BatteryMode.MANUAL
        )
        assert op == ""
        assert reserve == -1
        assert export == ""
        assert grid_charging == False


# =============================================================================
# STARTUP GRACE PERIOD TESTS
# =============================================================================


class TestStartupGracePeriod:
    """Tests for startup grace period logic."""

    def test_startup_grace_prevents_evaluation(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """State machine should skip evaluation during grace period."""
        state_machine.set_startup_grace(grace_seconds=30)

        # Create a mock computation engine
        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # Try to evaluate
        import asyncio

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should not have issued any commands
        mock_battery_controller.set_self_consumption.assert_not_called()

    def test_startup_grace_infers_mode_after_expiry(
        self, state_machine, coordinator_data
    ):
        """After grace period, should infer hardware mode."""
        # Set a very short grace period that's already expired (timezone-aware)
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)

        # Create a mock computation engine
        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # Set up for a mode match
        coordinator_data.force_charge_active = False
        coordinator_data.boost_charge_active = False
        coordinator_data.force_discharge_active = False

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should have inferred SELF_CONSUMPTION
        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION

    def test_startup_grace_expiry_stays_self_consumption_when_not_ready(
        self, state_machine, coordinator_data
    ):
        """Issue #349: grace ends but automation isn't ready yet (missing
        entities) — stay in SELF_CONSUMPTION rather than infer from
        potentially-stale hardware state, and return early."""
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)
        coordinator_data.automation_ready = False
        coordinator_data.automation_ready_missing = ["sensor.missing_price"]

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
        assert state_machine._skip_next_debounce is True


# =============================================================================
# MODE TRANSITION TESTS
# =============================================================================


class TestModeTransitions:
    """Tests for mode transition execution."""

    def test_transition_to_self_consumption(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Test transition to SELF_CONSUMPTION mode from SPIKE_DISCHARGE (immediate)."""
        # Start from SPIKE_DISCHARGE (has immediate transition to SELF_CONSUMPTION)
        state_machine._commanded_mode = BatteryMode.SPIKE_DISCHARGE
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        # Set hardware state to match SPIKE_DISCHARGE so inference works
        coordinator_data.force_discharge_active = True

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        mock_battery_controller.set_self_consumption.assert_called_once()

    def test_transition_to_grid_charging(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Test transition to GRID_CHARGING mode (immediate - 0 debounce)."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # Mock dt_util.now to return a time far enough in the past to satisfy debounce
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            # First call starts debounce, second call returns time after debounce
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 5, 0)  # 5 min later
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        mock_battery_controller.set_force_charge.assert_called_once()
        assert state_machine._commanded_mode == BatteryMode.GRID_CHARGING

    def test_transition_to_boost_charging(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Test transition to BOOST_CHARGING mode (immediate - 0 debounce)."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.BOOST_CHARGING

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 5, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        mock_battery_controller.set_boost_charge.assert_called_once()
        assert state_machine._commanded_mode == BatteryMode.BOOST_CHARGING

    def test_transition_to_spike_discharge(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Test transition to SPIKE_DISCHARGE mode (immediate - 0 debounce)."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SPIKE_DISCHARGE

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        mock_battery_controller.set_force_discharge.assert_called_once()

    def test_transition_to_proactive_export(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Test transition to PROACTIVE_EXPORT mode (2 min debounce)."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT

        # The mode has been continuously desired since 16:00, so the 2 min
        # debounce is already served when the evaluation runs at 16:03.
        state_machine._mode_desired_since[BatteryMode.PROACTIVE_EXPORT] = dt_aware(
            2026, 2, 16, 16, 0, 0
        )

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(
                2026, 2, 16, 16, 3, 0
            )  # 3 min later > 2 min debounce
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        mock_battery_controller.set_proactive_export.assert_called_once()
        assert state_machine._commanded_mode == BatteryMode.PROACTIVE_EXPORT

    def test_failed_transition_keeps_previous_mode(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Failed transition should not update commanded_mode."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SPIKE_DISCHARGE  # Use immediate mode

        # Make the transition fail
        mock_battery_controller.set_force_discharge = AsyncMock(return_value=False)

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should still be SELF_CONSUMPTION
        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


# =============================================================================
# DEBOUNCE BEHAVIOR TESTS
# =============================================================================


class TestDebounceBehavior:
    """Tests for debounce timer behavior during evaluation."""

    def test_debounce_waits_full_period_for_proactive_export(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Should wait full debounce period before transitioning to PROACTIVE_EXPORT."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # First evaluation should start debounce timer (but not transition yet)
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 0, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Should NOT have transitioned yet (2 minute debounce, only 0 minutes elapsed)
        mock_battery_controller.set_proactive_export.assert_not_called()

        # Should have recorded when PROACTIVE_EXPORT was first desired
        assert BatteryMode.PROACTIVE_EXPORT in state_machine._mode_desired_since

    def test_debounce_clears_stale_timers(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Debounce timers for non-desired modes should be cleared."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION

        # Set up stale timer for BOOST_CHARGING
        state_machine._mode_desired_since[BatteryMode.BOOST_CHARGING] = dt_aware(
            2020, 1, 1, 0, 0, 0
        )

        # Use PROACTIVE_EXPORT which has debounce, so timer tracking happens
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 0, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Stale timer should be cleared
        assert BatteryMode.BOOST_CHARGING not in state_machine._mode_desired_since
        # New timer for desired mode should be started
        assert BatteryMode.PROACTIVE_EXPORT in state_machine._mode_desired_since


# =============================================================================
# AUTOMATION DISABLED TEST
# =============================================================================


class TestAutomationDisabled:
    """Tests for behavior when automation is disabled."""

    def test_automation_disabled_sets_manual_mode(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """When automation disabled, should set MANUAL mode."""

        # Override the switch state to disable automation
        def disabled_switch_state(key):
            if key == "automation_enabled":
                return False
            return False

        state_machine._get_switch_state = disabled_switch_state
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should be in MANUAL mode
        assert state_machine._commanded_mode == BatteryMode.MANUAL
        # Should not issue any commands
        mock_battery_controller.set_force_charge.assert_not_called()


# =============================================================================
# HEALTH CHECK TESTS
# =============================================================================


class TestHealthCheck:
    """Tests for health check validation."""

    def test_health_check_verifies_state(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Health check should verify hardware state matches commanded mode."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Health check should have been called
        mock_battery_controller.verify_current_state.assert_called()

    def test_health_check_correction_cooldown(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Health check should respect correction cooldown."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # First, fail the health check
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)

        # First evaluation - should attempt correction
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        first_call_count = mock_battery_controller.set_self_consumption.call_count

        # Second evaluation immediately - should be blocked by cooldown
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should not have made another correction attempt
        assert (
            mock_battery_controller.set_self_consumption.call_count == first_call_count
        )

    @pytest.mark.asyncio
    async def test_mismatch_log_says_none_since_restart_before_first_transition(
        self, state_machine, coordinator_data, mock_battery_controller, caplog
    ):
        """Issue #1209: no transition since restart reads "none since restart".

        _last_successful_transition is in-memory and only set by a real mode
        transition, so after a restart it is None until the first one. "never"
        read like a failure.
        """
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 10
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)
        mock_battery_controller._get_entity_id.return_value = "switch.grid_charging"
        mock_battery_controller._read_bool.return_value = False

        with caplog.at_level(logging.WARNING):
            await state_machine._perform_health_check(coordinator_data)

        assert "Last successful transition: none since restart" in caplog.text
        assert "Last successful transition: never" not in caplog.text


class TestHealthCheckCloudSyncSuppression:
    """Issue #1217: the #394 cloud-sync suppression must see the pre-correction mismatch.

    Tesla's cloud flips allow_charging_from_grid back on roughly hourly. The
    health check corrects it; the notification for that correction is meant to
    be suppressed. The mismatch used to be read after the correction, when the
    hardware already matched, so the suppression never triggered.
    """

    # mode -> (tracked-reserve attribute, reserve, hardware operation mode)
    MODE_STATE = {
        BatteryMode.SELF_CONSUMPTION: (
            "_self_consumption_reserve",
            10,
            "self_consumption",
        ),
        BatteryMode.DEMAND_BLOCK: ("_self_consumption_reserve", 10, "self_consumption"),
        BatteryMode.HOLD: ("_self_consumption_reserve", 80, "self_consumption"),
        BatteryMode.PROACTIVE_EXPORT: ("_proactive_export_reserve", 45, "autonomous"),
        BatteryMode.SPIKE_DISCHARGE: ("_spike_discharge_reserve", 45, "autonomous"),
    }

    @staticmethod
    def _wire(state_machine, coordinator_data, mock_battery_controller, mode):
        """Put the machine in *mode* with grid charging reverted to allowed.

        Returns the real NotificationService (delivery mocked) and the fake
        hardware dict, whose grid flag the correction flips back off.
        """
        from custom_components.localshift.services.notification_service import (
            NotificationService,
        )

        attr, reserve, op_mode = TestHealthCheckCloudSyncSuppression.MODE_STATE[mode]
        service = NotificationService(
            MagicMock(), MagicMock(), MagicMock(), get_switch_state_func=None
        )
        service.send_notification = AsyncMock()
        state_machine._notification_service = service

        state_machine._commanded_mode = mode
        setattr(state_machine, attr, float(reserve))
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None
        coordinator_data.operation_mode = op_mode
        coordinator_data.backup_reserve = reserve
        coordinator_data.soc = 50.0
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False

        hardware = {"grid_charging": True}

        async def _correct(*_args, **_kwargs):
            hardware["grid_charging"] = False
            return True

        for setter in (
            "set_self_consumption",
            "set_force_discharge",
            "set_proactive_export",
        ):
            setattr(mock_battery_controller, setter, AsyncMock(side_effect=_correct))
        # HOLD's correction re-reads SOC from hardware for its reserve.
        mock_battery_controller.read_fresh_soc.return_value = float(reserve)
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)
        mock_battery_controller._get_entity_id.return_value = "switch.grid_charging"
        mock_battery_controller._read_switch.side_effect = lambda _entity: hardware[
            "grid_charging"
        ]
        return service, hardware

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", list(MODE_STATE))
    async def test_grid_charging_only_reversion_corrected_sends_no_notification(
        self, state_machine, coordinator_data, mock_battery_controller, mode
    ):
        """Issue #1217 named test: corrected cloud-sync reversion is silent in every non-charge mode."""
        service, hardware = self._wire(
            state_machine, coordinator_data, mock_battery_controller, mode
        )

        await state_machine._perform_health_check(coordinator_data)

        # The correction really ran and put the hardware back.
        assert hardware["grid_charging"] is False
        service.send_notification.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unreadable_grid_switch_is_the_cloud_sync_case_not_a_new_alert(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """#1315: an unreadable switch is a grid-charging-only mismatch, so #394 applies."""
        service, hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.HOLD,
        )
        hardware["grid_charging"] = None
        # what the old bool read said for an unreadable switch: off
        mock_battery_controller._read_bool.side_effect = lambda _entity: False

        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_correction_sends_a_failed_notice_naming_why(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """#1315: a failed correction warns, says why, and never says 'applied'."""
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.PROACTIVE_EXPORT,
        )
        coordinator_data.backup_reserve = 20  # a real drift
        mock_battery_controller.last_write_failure = (
            "select.op_mode is unavailable, write refused"
        )
        for setter in (
            "set_self_consumption",
            "set_force_discharge",
            "set_proactive_export",
        ):
            setattr(mock_battery_controller, setter, AsyncMock(return_value=False))

        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_awaited_once()
        title, message = service.send_notification.await_args.args
        assert "FAILED" in title
        assert "select.op_mode is unavailable, write refused" in message
        assert "Correction applied" not in message

    @pytest.mark.asyncio
    async def test_a_pre_write_failure_does_not_reuse_an_earlier_reason(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """#1315: the reason is cleared as an attempt starts, not at its first write."""
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.PROACTIVE_EXPORT,
        )
        coordinator_data.backup_reserve = 20
        # An earlier attempt left a refused-write reason behind.
        mock_battery_controller.last_write_failure = "select.op_mode is unavailable"

        def _clear():
            mock_battery_controller.last_write_failure = None

        mock_battery_controller.clear_write_failure = MagicMock(side_effect=_clear)
        # This attempt fails before its first write, so records no reason.
        for setter in (
            "set_self_consumption",
            "set_force_discharge",
            "set_proactive_export",
        ):
            setattr(mock_battery_controller, setter, AsyncMock(return_value=False))

        await state_machine._perform_health_check(coordinator_data)

        message = service.send_notification.await_args.args[1]
        assert "reason not recorded" in message
        assert "select.op_mode is unavailable" not in message

    @pytest.mark.asyncio
    async def test_a_failed_correction_is_spaced_by_the_cooldown(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.PROACTIVE_EXPORT,
        )
        coordinator_data.backup_reserve = 20
        mock_battery_controller.last_write_failure = None
        for setter in (
            "set_self_consumption",
            "set_force_discharge",
            "set_proactive_export",
        ):
            setattr(mock_battery_controller, setter, AsyncMock(return_value=False))

        await state_machine._perform_health_check(coordinator_data)
        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_awaited_once()
        assert "reason not recorded" in service.send_notification.await_args.args[1]

    @pytest.mark.asyncio
    async def test_a_successful_correction_still_says_applied(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.PROACTIVE_EXPORT,
        )
        coordinator_data.backup_reserve = 20

        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_awaited_once()
        title, message = service.send_notification.await_args.args
        assert "FAILED" not in title
        assert "Correction applied" in message

    @pytest.mark.asyncio
    async def test_reserve_mismatch_still_notifies(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """A reserve drift alongside the reversion is a real correction: notify."""
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.PROACTIVE_EXPORT,
        )
        coordinator_data.backup_reserve = 20

        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_operation_mismatch_still_notifies(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """An operation-mode drift alongside the reversion is a real correction: notify."""
        service, _hardware = self._wire(
            state_machine,
            coordinator_data,
            mock_battery_controller,
            BatteryMode.HOLD,
        )
        coordinator_data.operation_mode = "autonomous"

        await state_machine._perform_health_check(coordinator_data)

        service.send_notification.assert_awaited_once()


class TestProactiveExportReserveStep:
    """Issue #1081: PROACTIVE_EXPORT must re-step its reserve while it stays selected.

    The reserve (max(minimum_target_soc, SOC - 5)) was written once on entry. On
    2026-09-15 the planner re-selected export every minute from 05:52 to 08:45,
    but SOC had drained to the 27% entry reserve by 06:00 and nothing moved it:
    the Powerwall sat pinned, importing house load from grid and exporting PV,
    while the health check re-asserted the stale 27.
    """

    @pytest.fixture
    def exporting(self, state_machine, coordinator_data, mock_battery_controller):
        """Commanded and desired PROACTIVE_EXPORT with a tracked entry reserve of 27."""
        state_machine._commanded_mode = BatteryMode.PROACTIVE_EXPORT
        state_machine._proactive_export_reserve = 27.0
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT
        coordinator_data.soc = 26.6
        mock_battery_controller.read_fresh_soc = MagicMock(return_value=26.6)
        mock_battery_controller.set_proactive_export_reserve = AsyncMock(
            return_value=True
        )
        return state_machine

    @pytest.mark.asyncio
    async def test_steps_reserve_when_soc_reaches_tracked_reserve(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """SOC at the entry reserve re-steps it to max(floor, SOC - 5)."""
        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_awaited_once_with(
            pytest.approx(21.6), False
        )
        assert exporting._proactive_export_reserve == pytest.approx(21.6)

    @pytest.mark.asyncio
    async def test_step_skips_health_check_that_tick(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """The health check would read the pre-write hardware reserve, so skip it."""
        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.verify_current_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_step_while_soc_above_reserve(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """Still draining toward the reserve: leave it, run the health check."""
        mock_battery_controller.read_fresh_soc.return_value = 35.0

        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_not_awaited()
        assert exporting._proactive_export_reserve == 27.0
        mock_battery_controller.verify_current_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_step_at_minimum_target_floor(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """The reserve never steps below minimum_target_soc (#974 floor)."""
        exporting._proactive_export_reserve = float(DEFAULT_MINIMUM_TARGET_SOC)
        mock_battery_controller.read_fresh_soc.return_value = (
            DEFAULT_MINIMUM_TARGET_SOC + 0.3
        )

        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_not_awaited()
        mock_battery_controller.verify_current_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_falls_back_to_cached_soc(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """A failed fresh read uses the coordinator's cached SOC."""
        mock_battery_controller.read_fresh_soc.return_value = None
        coordinator_data.soc = 27.0

        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_awaited_once_with(
            pytest.approx(22.0), False
        )

    @pytest.mark.asyncio
    async def test_unpopulated_soc_does_not_step(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """SOC 0 (entity unpopulated, #895) must not drop the reserve to the floor."""
        mock_battery_controller.read_fresh_soc.return_value = None
        coordinator_data.soc = 0.0

        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_not_awaited()
        assert exporting._proactive_export_reserve == 27.0

    @pytest.mark.asyncio
    async def test_failed_write_keeps_tracked_reserve(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """A failed write leaves tracking unchanged and lets the health check run."""
        mock_battery_controller.set_proactive_export_reserve.return_value = False

        await exporting._handle_stable_mode(coordinator_data)

        assert exporting._proactive_export_reserve == 27.0
        mock_battery_controller.verify_current_state.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dry_run_does_not_step(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """Dry run issues no hardware writes."""
        exporting._get_switch_state = lambda key: key == "dry_run"

        await exporting._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_not_awaited()
        assert exporting._proactive_export_reserve == 27.0

    @pytest.mark.asyncio
    async def test_other_modes_do_not_step(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Only PROACTIVE_EXPORT re-steps; a leftover tracked value is ignored."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._proactive_export_reserve = 27.0
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller.read_fresh_soc = MagicMock(return_value=26.6)
        mock_battery_controller.set_proactive_export_reserve = AsyncMock(
            return_value=True
        )

        await state_machine._handle_stable_mode(coordinator_data)

        mock_battery_controller.set_proactive_export_reserve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_incident_replay_trickles_down_to_floor(
        self, exporting, coordinator_data, mock_battery_controller
    ):
        """2026-09-15 replay: export keeps stepping 5pp at a time until the floor."""
        written = []

        async def _record(reserve, dry_run):
            written.append(reserve)
            return True

        mock_battery_controller.set_proactive_export_reserve.side_effect = _record

        # Battery drains to each new reserve between ticks, then pins there.
        for soc in (26.6, 26.2, 21.8, 21.6, 20.4, 20.2):
            mock_battery_controller.read_fresh_soc.return_value = soc
            await exporting._handle_stable_mode(coordinator_data)

        assert written == [
            pytest.approx(21.6),
            pytest.approx(20.0),
        ]
        assert exporting._proactive_export_reserve == pytest.approx(20.0)


class TestSpikeDischargeHealthCheckReserve:
    """Issue #972: the health check must expect the reserve actually written.

    _build_spike_discharge_config writes spike_reserve_soc when the
    conservative switch is on (typically 20-60) or minimum_target_soc
    otherwise, but the health check expected a hardcoded 10. With the
    validator's abs(actual - expected) < 1 tolerance, every conservative spike
    mismatched every tick and re-issued the transition (plus a Health Check
    Correction notification) every 5 minutes.
    """

    @pytest.mark.asyncio
    async def test_conservative_reserve_tracked_after_transition(
        self, state_machine, coordinator_data
    ):
        """A conservative SPIKE_DISCHARGE transition tracks the reserve used."""
        coordinator_data.spike_in_conservative_mode = True
        coordinator_data.spike_reserve_soc = 45.0

        success = await state_machine._execute_mode_transition(
            coordinator_data, BatteryMode.SPIKE_DISCHARGE
        )

        assert success is True
        assert state_machine._spike_discharge_reserve == 45.0

    @pytest.mark.asyncio
    async def test_non_conservative_transition_tracks_minimum_target(
        self, state_machine, coordinator_data
    ):
        """A non-conservative SPIKE_DISCHARGE tracks minimum_target_soc (20 default)."""
        coordinator_data.spike_in_conservative_mode = False

        success = await state_machine._execute_mode_transition(
            coordinator_data, BatteryMode.SPIKE_DISCHARGE
        )

        assert success is True
        assert state_machine._spike_discharge_reserve == DEFAULT_MINIMUM_TARGET_SOC

    @pytest.mark.asyncio
    async def test_reserve_cleared_on_other_mode_transition(
        self, state_machine, coordinator_data
    ):
        """Leaving SPIKE_DISCHARGE clears the tracked reserve (falls back to 10)."""
        coordinator_data.spike_in_conservative_mode = True
        coordinator_data.spike_reserve_soc = 45.0
        await state_machine._execute_mode_transition(
            coordinator_data, BatteryMode.SPIKE_DISCHARGE
        )
        assert state_machine._spike_discharge_reserve == 45.0

        await state_machine._execute_mode_transition(
            coordinator_data, BatteryMode.SELF_CONSUMPTION
        )

        assert state_machine._spike_discharge_reserve is None

    async def _command_conservative_spike(self, state_machine, coordinator_data):
        """Command SPIKE_DISCHARGE with a conservative reserve of 45."""
        coordinator_data.spike_in_conservative_mode = True
        coordinator_data.spike_reserve_soc = 45.0
        result = await state_machine._execute_mode_transition(
            coordinator_data, BatteryMode.SPIKE_DISCHARGE
        )
        # _execute_mode_transition does not set _commanded_mode; in production
        # _finalize_successful_transition does that after it returns. The health
        # check reads _commanded_mode to pick its expectations, so model the
        # post-transition state the same way.
        state_machine._commanded_mode = BatteryMode.SPIKE_DISCHARGE
        return result

    @pytest.mark.asyncio
    async def test_health_check_uses_conservative_reserve(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
        mock_notification_service,
    ):
        """Issue #972 named test: hardware reports 45, expected reserve is 45,
        and no correction fires."""
        assert await self._command_conservative_spike(state_machine, coordinator_data)

        # Hardware now reports exactly what we commanded.
        coordinator_data.operation_mode = "autonomous"
        coordinator_data.backup_reserve = 45.0
        coordinator_data.manual_override = False
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        # Clear grace/cooldown so the health check actually evaluates.
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None
        mock_battery_controller.set_force_discharge.reset_mock()

        await state_machine._perform_health_check(coordinator_data)

        mock_battery_controller.verify_current_state.assert_awaited_once()
        assert (
            mock_battery_controller.verify_current_state.await_args.kwargs[
                "expected_backup_reserve"
            ]
            == 45
        )
        # No correction: the transition is not re-issued, no notification.
        mock_battery_controller.set_force_discharge.assert_not_called()
        mock_notification_service.send_health_correction_notification.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_health_check_corrects_genuine_drift(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
        mock_notification_service,
    ):
        """The correction path still fires when the reserve genuinely drifts.

        Guards against an over-broad fix that simply stops correcting.
        """
        assert await self._command_conservative_spike(state_machine, coordinator_data)

        coordinator_data.operation_mode = "autonomous"
        coordinator_data.backup_reserve = 45.0
        coordinator_data.manual_override = False
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None
        mock_battery_controller.set_force_discharge.reset_mock()
        # The verifier now reports drift (hardware reports something else).
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)
        mock_battery_controller._get_entity_id.return_value = "switch.grid_charging"
        mock_battery_controller._read_bool.return_value = True

        await state_machine._perform_health_check(coordinator_data)

        mock_battery_controller.set_force_discharge.assert_called_once()
        mock_notification_service.send_health_correction_notification.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_superseded_correction_is_not_reported(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
        mock_notification_service,
        caplog,
    ):
        """#1295: a manual write cut the correction short: no ERROR, no notice."""
        assert await self._command_conservative_spike(state_machine, coordinator_data)
        coordinator_data.operation_mode = "autonomous"
        coordinator_data.backup_reserve = 45.0
        coordinator_data.manual_override = False
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)
        mock_battery_controller._get_entity_id.return_value = "switch.grid_charging"
        mock_battery_controller._read_bool.return_value = True
        mock_notification_service.send_health_correction_notification.reset_mock()

        async def _superseded(*args, **kwargs):
            state_machine._recipe_superseded = True
            return False

        state_machine._execute_mode_transition = _superseded

        await state_machine._perform_health_check(coordinator_data)

        mock_notification_service.send_health_correction_notification.assert_not_awaited()
        assert "Correction FAILED" not in caplog.text

    @pytest.mark.asyncio
    async def test_health_check_untracked_spike_falls_back_to_10(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
    ):
        """Without a tracked reserve the expectation stays the 10 fallback."""
        state_machine._commanded_mode = BatteryMode.SPIKE_DISCHARGE
        state_machine._spike_discharge_reserve = None
        coordinator_data.manual_override = False
        coordinator_data.grid_services_active = False
        coordinator_data.storm_watch_active = False
        state_machine._last_successful_transition = None
        state_machine._last_health_correction = None

        await state_machine._perform_health_check(coordinator_data)

        assert (
            mock_battery_controller.verify_current_state.await_args.kwargs[
                "expected_backup_reserve"
            ]
            == 10
        )


# =============================================================================
# REACTIVE GRID CHARGING LISTENER TESTS (Issue #491)
# =============================================================================


class TestGridChargingListener:
    """Tests for the reactive grid_charging state-change listener (#491)."""

    _MACHINE_TRACK = (
        "custom_components.localshift.state.machine.async_track_state_change_event"
    )

    def _patch_track(self, monkeypatch):
        """Patch async_track_state_change_event, capturing entity_ids + callback."""
        captured = {}

        def _fake_track(hass, entity_ids, callback):
            captured["entity_ids"] = entity_ids
            captured["callback"] = callback
            return MagicMock()

        monkeypatch.setattr(self._MACHINE_TRACK, _fake_track)
        return captured

    def _make_event(self, state):
        """Build a fake state-change Event whose data carries new_state/old_state."""
        event = MagicMock()
        event.data = {
            "new_state": MagicMock(state=state),
            "old_state": MagicMock(state="off" if state == "on" else "on"),
        }
        return event

    def test_start_listener_registers_callback(
        self, state_machine, mock_hass, monkeypatch
    ):
        """start_grid_charging_listener should register a state-change listener."""
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)
        assert "callback" in captured
        assert len(captured["entity_ids"]) == 1

    def test_start_listener_is_idempotent(self, state_machine, mock_hass, monkeypatch):
        """Calling start twice should only register once."""
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)
        state_machine.start_grid_charging_listener(mock_hass)
        assert "callback" in captured

    def test_stop_listener_calls_unsubscribe(self, state_machine, mock_hass):
        """stop_grid_charging_listener should call the listener handle."""
        handle = MagicMock()
        state_machine._grid_charging_listener = handle
        state_machine.stop_grid_charging_listener()
        handle.assert_called_once()
        assert state_machine._grid_charging_listener is None

    def test_stop_listener_noop_when_none(self, state_machine, caplog):
        """stop_grid_charging_listener should not error when no listener is active."""
        state_machine._grid_charging_listener = None

        with caplog.at_level(logging.DEBUG):
            state_machine.stop_grid_charging_listener()

        # Nothing was registered, so nothing is reported as unregistered.
        assert state_machine._grid_charging_listener is None
        assert "Unregistered grid_charging state listener" not in caplog.text

    @pytest.mark.asyncio
    async def test_reactive_correction_turns_off_grid_charging(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """Listener should turn off grid_charging when it flips to on in self_consumption."""
        from custom_components.localshift.const import BatteryMode

        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )

        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        # Fire the listener callback manually
        captured["callback"](self._make_event("on"))

        # Give the task a tick to complete
        await asyncio.sleep(0)

        mock_hass.services.async_call.assert_called_once_with(
            "switch",
            "turn_off",
            {"entity_id": "switch.my_home_allow_charging_from_grid"},
            blocking=True,
        )

    @pytest.mark.asyncio
    async def test_reactive_correction_skips_when_tesla_override_active(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """Listener should skip correction when Tesla override is active."""
        from custom_components.localshift.const import BatteryMode

        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._tesla_override_detected = True
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )

        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        captured["callback"](self._make_event("on"))
        await asyncio.sleep(0)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_reactive_correction_skips_in_grid_charging_mode(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """Listener should do nothing when commanded mode is GRID_CHARGING."""
        from custom_components.localshift.const import BatteryMode

        state_machine._commanded_mode = BatteryMode.GRID_CHARGING
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )

        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        captured["callback"](self._make_event("on"))
        await asyncio.sleep(0)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_reactive_correction_noop_when_switch_turns_off(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """Listener should not act when the switch turns off (only on)."""
        from custom_components.localshift.const import BatteryMode

        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )

        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        captured["callback"](self._make_event("off"))
        await asyncio.sleep(0)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_own_boost_entry_write_is_not_reverted(
        self,
        state_machine,
        mock_hass,
        mock_battery_controller,
        coordinator_data,
        monkeypatch,
        caplog,
    ):
        """Issue #1160: entering boost from self_consumption, the controller's
        first write turns grid charging on. The switch's state event arrives
        while the transition is still in flight and ``_commanded_mode`` is still
        SELF_CONSUMPTION (it is only set after every write lands), so the
        listener used to turn the switch straight back off and the controller's
        read-back failed. Live 14 Oct 08:11:44-49: one wasted retry, ~4 s."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )
        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        async def _boost_with_own_switch_event(data, dry_run, **_kwargs):
            # The switch.turn_on lands and its state event fires mid-transition,
            # then the client waits before reading the switch back.
            captured["callback"](self._make_event("on"))
            for _ in range(3):
                await asyncio.sleep(0)
            return True

        mock_battery_controller.set_boost_charge = AsyncMock(
            side_effect=_boost_with_own_switch_event
        )
        now = datetime.now(UTC)
        state_machine._mode_desired_since[BatteryMode.BOOST_CHARGING] = now

        with caplog.at_level(logging.INFO):
            await state_machine._execute_transition_with_validation(
                coordinator_data, BatteryMode.BOOST_CHARGING, now
            )
            await asyncio.sleep(0)

        mock_hass.services.async_call.assert_not_called()
        assert state_machine._commanded_mode == BatteryMode.BOOST_CHARGING
        assert state_machine._last_health_correction is None
        assert "Grid charging re-enabled while in" not in caplog.text
        # The attribution line still records the event, flagged in-transition.
        assert "in_transition=True" in caplog.text
        assert "commanded_mode=self_consumption" in caplog.text

    @pytest.mark.asyncio
    async def test_external_flip_logs_attribution_before_correcting(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch, caplog
    ):
        """Issue #1160: an external flip outside a transition is still
        corrected, and an INFO line carrying the event's context ids and old
        state is logged first so the writer can be identified."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller._get_entity_id.return_value = (
            "switch.my_home_allow_charging_from_grid"
        )
        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        state_machine.start_grid_charging_listener(mock_hass)

        event = self._make_event("on")
        event.context = MagicMock(id="ctx-1", parent_id="parent-1", user_id=None)

        with caplog.at_level(logging.INFO):
            captured["callback"](event)
            await asyncio.sleep(0)

        mock_hass.services.async_call.assert_called_once()
        attribution = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.INFO and "context_id=ctx-1" in r.getMessage()
        ]
        assert len(attribution) == 1
        assert "parent_id=parent-1" in attribution[0]
        assert "user_id=None" in attribution[0]
        assert "old_state=off" in attribution[0]
        assert "in_transition=False" in attribution[0]
        assert "commanded_mode=self_consumption" in attribution[0]
        # Logged before the correction's WARNING.
        messages = [r.getMessage() for r in caplog.records]
        warning_idx = next(
            i for i, m in enumerate(messages) if "re-enabled while in" in m
        )
        assert messages.index(attribution[0]) < warning_idx


class TestGridChargingListenerCooldown:
    """Issue #1208: the listener must not drop a flip inside the cooldown.

    It used to share the health check's 5-minute cooldown, so a second flip
    arriving inside it (the second of a pair, or after a reserve correction)
    was dropped and the switch stayed on until the health check caught it.
    """

    _MACHINE_TRACK = TestGridChargingListener._MACHINE_TRACK
    _patch_track = TestGridChargingListener._patch_track
    _make_event = TestGridChargingListener._make_event
    _ENTITY = "switch.my_home_allow_charging_from_grid"
    _MACHINE_CALL_LATER = "custom_components.localshift.state.machine.async_call_later"
    _MACHINE_NOW = "custom_components.localshift.state.machine.dt_util.now"

    def _arm(self, state_machine, mock_hass, mock_battery_controller, monkeypatch):
        """Listener registered in self_consumption with a controllable clock."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        mock_battery_controller._get_entity_id.return_value = self._ENTITY
        mock_battery_controller._read_bool.return_value = True
        mock_hass.services.async_call = AsyncMock(return_value=True)
        mock_hass.async_create_task = asyncio.create_task
        captured = self._patch_track(monkeypatch)
        scheduled = []
        # #1211: the unattended-charging timer is tracked apart from the re-checks.
        unattended = captured["unattended"] = []

        def _fake_call_later(hass, delay, action):
            cancel = MagicMock()
            target = (
                unattended
                if delay == GRID_CHARGING_UNATTENDED_ALERT_SECONDS
                else scheduled
            )
            target.append({"delay": delay, "action": action, "cancel": cancel})
            return cancel

        monkeypatch.setattr(self._MACHINE_CALL_LATER, _fake_call_later)
        clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
        monkeypatch.setattr(self._MACHINE_NOW, lambda: clock["now"])
        state_machine.start_grid_charging_listener(mock_hass)
        return captured, scheduled, clock

    async def _flip(self, captured):
        captured["callback"](self._make_event("on"))
        for _ in range(3):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_flip_inside_health_check_cooldown_is_corrected(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """A health-check correction a minute ago no longer blocks the listener."""
        captured, _, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        state_machine._last_health_correction = clock["now"] - timedelta(minutes=1)

        await self._flip(captured)

        mock_hass.services.async_call.assert_called_once_with(
            "switch", "turn_off", {"entity_id": self._ENTITY}, blocking=True
        )

    @pytest.mark.asyncio
    async def test_second_flip_of_a_pair_is_corrected_promptly(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """The live pattern: a second flip just inside 5 minutes of the first."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )

        await self._flip(captured)
        clock["now"] += timedelta(minutes=4, seconds=59)
        await self._flip(captured)

        assert mock_hass.services.async_call.await_count == 2
        assert scheduled == []
        # A listener write no longer stamps the health check's cooldown.
        assert state_machine._last_health_correction is None

    @pytest.mark.asyncio
    async def test_bounce_inside_listener_guard_is_rechecked_once(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """A Powerwall that refuses the write (switch bounces straight back on)
        gets one deferred re-check per guard interval, never a tight loop."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )

        async def _refuse(*_args, **_kwargs):
            captured["callback"](self._make_event("on"))
            return True

        mock_hass.services.async_call = AsyncMock(side_effect=_refuse)

        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)
        await self._flip(captured)

        assert mock_hass.services.async_call.await_count == 1
        assert len(scheduled) == 1
        assert 0 < scheduled[0]["delay"] <= 60

        clock["now"] += timedelta(seconds=scheduled[0]["delay"])
        scheduled[0]["action"](clock["now"])
        for _ in range(3):
            await asyncio.sleep(0)

        assert mock_hass.services.async_call.await_count == 2
        assert len(scheduled) == 2

    @pytest.mark.asyncio
    async def test_failed_write_is_not_retried_by_the_listener(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """A write that raises leaves the retry to the health check."""
        captured, scheduled, _ = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        mock_hass.services.async_call = AsyncMock(side_effect=RuntimeError("refused"))

        await self._flip(captured)

        assert mock_hass.services.async_call.await_count == 1
        assert scheduled == []

    @pytest.mark.asyncio
    async def test_hung_listener_write_times_out_and_is_not_retried(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """The listener's write is bounded too (#1369)."""
        from custom_components.localshift.integration import client as client_module

        monkeypatch.setattr(client_module, "SERVICE_CALL_TIMEOUT_SECONDS", 0.01)
        captured, scheduled, _ = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )

        async def _hang(*_a, **_k):
            await asyncio.Event().wait()

        mock_hass.services.async_call = AsyncMock(side_effect=_hang)

        captured["callback"](self._make_event("on"))
        await asyncio.wait_for(asyncio.sleep(0.1), 1)

        assert mock_hass.services.async_call.await_count == 1
        assert scheduled == []

    @pytest.mark.asyncio
    async def test_outer_cancel_during_listener_write_propagates_unstamped(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """A cancel from outside is not a timeout and records no correction."""
        self._arm(state_machine, mock_hass, mock_battery_controller, monkeypatch)

        async def _hang(*_a, **_k):
            await asyncio.Event().wait()

        mock_hass.services.async_call = AsyncMock(side_effect=_hang)
        before = state_machine._last_listener_correction

        task = asyncio.create_task(
            state_machine._reactive_correct_grid_charging(mock_hass, self._ENTITY)
        )
        for _ in range(3):
            await asyncio.sleep(0)
        assert mock_hass.services.async_call.await_count == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert state_machine._last_listener_correction == before

    @pytest.mark.asyncio
    async def test_recheck_writes_nothing_once_the_switch_is_off(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)
        assert len(scheduled) == 1

        mock_battery_controller._read_bool.return_value = False
        clock["now"] += timedelta(minutes=1)
        scheduled[0]["action"](clock["now"])
        for _ in range(3):
            await asyncio.sleep(0)

        assert mock_hass.services.async_call.await_count == 1

    @pytest.mark.asyncio
    async def test_flip_during_manual_write_in_flight_is_not_corrected(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """Issue #1160 guard holds for the flip and for a deferred re-check."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        async with state_machine.manual_mode_write():
            await self._flip(captured)
        mock_hass.services.async_call.assert_not_called()

        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)
        assert len(scheduled) == 1

        clock["now"] += timedelta(minutes=1)
        async with state_machine.manual_mode_write():
            scheduled[0]["action"](clock["now"])
            for _ in range(3):
                await asyncio.sleep(0)

        assert mock_hass.services.async_call.await_count == 1

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        captured, scheduled, _ = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        state_machine._get_switch_state = lambda key: key == "dry_run"

        await self._flip(captured)
        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()
        assert scheduled == []

    @pytest.mark.asyncio
    async def test_unload_cancels_a_scheduled_recheck(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)
        assert len(scheduled) == 1

        state_machine.stop_grid_charging_listener()

        scheduled[0]["cancel"].assert_called_once()
        assert state_machine._grid_charging_recheck is None

    def _refuse_writes(self, captured, mock_hass):
        """A Powerwall that turns grid charging straight back on after each write."""

        async def _refuse(*_args, **_kwargs):
            captured["callback"](self._make_event("on"))
            return True

        mock_hass.services.async_call = AsyncMock(side_effect=_refuse)

    async def _fire_latest_recheck(self, scheduled, clock):
        """Advance the clock to the newest re-check and run it."""
        clock["now"] += timedelta(seconds=scheduled[-1]["delay"])
        scheduled[-1]["action"](clock["now"])
        for _ in range(3):
            await asyncio.sleep(0)

    @staticmethod
    def _back_off_warnings(caplog):
        return [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "keeps reverting" in r.getMessage()
        ]

    @pytest.mark.asyncio
    async def test_persistent_bounce_backs_off_to_the_health_check_cadence(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch, caplog
    ):
        """Review finding on #1230: a switch that keeps reverting was corrected
        every 60 s forever. Re-checks now double per recurrence, capped at the
        health check's correction cooldown. The one WARNING comes only when
        the guard reaches that cap (a sustained bounce); doublings are DEBUG."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        self._refuse_writes(captured, mock_hass)

        with caplog.at_level(logging.WARNING):
            await self._flip(captured)
            delays = []
            warnings_after = []
            for _ in range(6):
                delays.append(scheduled[-1]["delay"])
                await self._fire_latest_recheck(scheduled, clock)
                warnings_after.append(len(self._back_off_warnings(caplog)))

        assert delays == [60, 120, 240, 300, 300, 300]
        assert mock_hass.services.async_call.await_count == 7
        assert warnings_after == [0, 0, 1, 1, 1, 1]

    @pytest.mark.asyncio
    async def test_ordinary_pair_logs_no_back_off_warning(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch, caplog
    ):
        """The hourly cloud reversion comes as a pair about 5 minutes apart
        (#1208). It doubles the guard but must not WARN once an hour forever."""
        captured, _, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )

        with caplog.at_level(logging.WARNING):
            for _ in range(3):  # three hours of pairs
                await self._flip(captured)
                clock["now"] += timedelta(minutes=4, seconds=59)
                await self._flip(captured)
                clock["now"] += timedelta(minutes=55)

        assert mock_hass.services.async_call.await_count == 6
        assert self._back_off_warnings(caplog) == []

    @pytest.mark.asyncio
    async def test_back_off_resets_once_a_correction_holds(
        self, state_machine, mock_hass, mock_battery_controller, monkeypatch
    ):
        """A correction that holds for the reset window ends the back-off: the
        next isolated flip gets the normal 60 s guard again."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        self._refuse_writes(captured, mock_hass)
        await self._flip(captured)
        for _ in range(3):
            await self._fire_latest_recheck(scheduled, clock)
        assert scheduled[-1]["delay"] == 300

        # The Powerwall stops fighting: this re-check's write holds.
        mock_hass.services.async_call = AsyncMock(return_value=True)
        await self._fire_latest_recheck(scheduled, clock)
        rechecks = len(scheduled)

        clock["now"] += timedelta(minutes=10)
        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)

        assert mock_hass.services.async_call.await_count == 2
        assert len(scheduled) == rechecks + 1
        assert scheduled[-1]["delay"] == 55

    @pytest.mark.asyncio
    async def test_health_check_still_corrects_drift_during_a_bounce(
        self,
        state_machine,
        mock_hass,
        mock_battery_controller,
        coordinator_data,
        monkeypatch,
    ):
        """Review finding on #1230: each listener write stamped the health
        check's cooldown, so during a bounce operation-mode or reserve drift
        was never corrected. The health check keeps its own cadence."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        self._refuse_writes(captured, mock_hass)
        await self._flip(captured)
        await self._fire_latest_recheck(scheduled, clock)
        assert mock_hass.services.async_call.await_count == 2

        # Operation mode has drifted as well; the health check's next tick.
        clock["now"] += timedelta(minutes=1)
        coordinator_data.operation_mode = "autonomous"
        mock_battery_controller.verify_current_state = AsyncMock(return_value=False)
        mock_battery_controller.set_self_consumption.reset_mock()

        await state_machine._perform_health_check(coordinator_data)

        mock_battery_controller.set_self_consumption.assert_called_once()

    @pytest.mark.parametrize(
        "charge_mode", [BatteryMode.GRID_CHARGING, BatteryMode.BOOST_CHARGING]
    )
    @pytest.mark.asyncio
    async def test_recheck_writes_nothing_once_the_mode_wants_grid_charging(
        self,
        state_machine,
        mock_hass,
        mock_battery_controller,
        monkeypatch,
        charge_mode,
    ):
        """A re-check scheduled in a non-charge mode must not turn grid
        charging off if the commanded mode has since become a charge mode."""
        captured, scheduled, clock = self._arm(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        await self._flip(captured)
        clock["now"] += timedelta(seconds=5)
        await self._flip(captured)
        assert len(scheduled) == 1

        state_machine._commanded_mode = charge_mode
        await self._fire_latest_recheck(scheduled, clock)

        assert mock_hass.services.async_call.await_count == 1
        assert len(scheduled) == 1


# =============================================================================
# MANUAL OVERRIDE TESTS
# =============================================================================


class TestManualOverride:
    """Tests for manual override handling."""

    def test_manual_override_timeout_clears(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Manual override should clear after timeout."""
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True

        # Set manual override time to 25 hours ago (beyond default 24h timeout)
        state_machine._manual_override_set_at = dt_aware(2020, 1, 1, 0, 0, 0)

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Manual override should be cleared
        assert coordinator_data.manual_override == False

    def test_manual_override_timeout_clears_via_data_stamp(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Issue #934: a manual entry stamped only on
        ``data.manual_override_set_at`` (the attribute
        ``LocalShiftCoordinator.set_manual_override`` writes; it mirrors onto
        ``StateMachine._manual_override_set_at`` too, but only once a state
        machine reference exists) still times out — the handler must resolve
        either stamp, not just the local one."""
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True
        coordinator_data.manual_override_set_at = dt_aware(2020, 1, 1, 0, 0, 0)
        assert state_machine._manual_override_set_at is None

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        assert coordinator_data.manual_override is False
        assert coordinator_data.manual_override_set_at is None

    def test_manual_override_timeout_fires_with_automation_disabled(
        self,
        mock_battery_controller,
        mock_notification_service,
        mock_entity_validator,
        coordinator_data,
    ):
        """Issue #934 ordering regression — reproduces the live 27 Aug 2026
        10-hour computed_at freeze. Entering manual override via the select
        entity also turns the automation switch OFF. Before the fix,
        ``_evaluate_core`` checked ``_handle_automation_disabled()`` (which
        returns True and early-returns whenever automation is off) BEFORE
        ``_handle_manual_override_timeout`` ever ran — so an override entered
        this way could never reach the timeout handler and never clear.
        Automation staying off must not block the timeout from firing.
        """
        sm = StateMachine(
            mock_battery_controller,
            mock_notification_service,
            lambda key: False,  # automation_enabled OFF, as when manual is entered
            lambda key, default=None: {"manual_override_timeout": 24.0}.get(
                key, default
            ),
            mock_entity_validator,
        )
        sm._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True
        sm._manual_override_set_at = dt_aware(2020, 1, 1, 0, 0, 0)

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        asyncio.run(sm.evaluate_state_machine(coordinator_data, mock_engine))

        assert coordinator_data.manual_override is False
        assert sm._manual_override_set_at is None
        mock_notification_service.send_manual_override_timeout_notification.assert_awaited_once()
        # Review fix: automation is OFF in this scenario (the dominant real
        # path per issue #934 — manual entry via the select always disables
        # it first, and clearing manual_override does not flip it back on),
        # so the notification must report that honestly rather than the
        # blanket "Automation resuming" claim, which would tell the user to
        # stop watching a battery that never actually resumed autonomy.
        _, call_kwargs = (
            mock_notification_service.send_manual_override_timeout_notification.call_args
        )
        assert call_kwargs["automation_enabled"] is False

    def test_manual_override_self_heals_missing_stamp(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Issue #934 self-heal: a manual override observed with NO stamp on
        either side (some path bypassed the stamped entry point) must not stay
        un-timeoutable forever — the original defect was two guards that
        returned early with nothing ever stamping either attribute. The first
        evaluation arms the clock from `now`; a later evaluation past the
        timeout then clears it.
        """
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True
        assert state_machine._manual_override_set_at is None
        assert coordinator_data.manual_override_set_at is None

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        with patch(
            "custom_components.localshift.state.machine.dt_util.now",
            return_value=dt_aware(2026, 1, 1, 0, 0, 0),
        ):
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # First eval: self-healed by stamping, not yet cleared.
        assert coordinator_data.manual_override is True
        assert coordinator_data.manual_override_set_at == dt_aware(2026, 1, 1, 0, 0, 0)
        assert state_machine._manual_override_set_at == dt_aware(2026, 1, 1, 0, 0, 0)

        with patch(
            "custom_components.localshift.state.machine.dt_util.now",
            return_value=dt_aware(2026, 1, 2, 1, 0, 0),  # 25h later
        ):
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        assert coordinator_data.manual_override is False

    def test_manual_override_timeout_disabled_via_zero_config(
        self, state_machine, coordinator_data
    ):
        """timeout_hours <= 0 disables the auto-clear entirely."""
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True
        state_machine._manual_override_set_at = dt_aware(2020, 1, 1, 0, 0, 0)
        state_machine._get_option = lambda key, default=None: 0.0

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        assert coordinator_data.manual_override is True

    def test_manual_override_timeout_not_yet_elapsed(
        self, state_machine, coordinator_data
    ):
        """Manual override stays set when the timeout hasn't elapsed yet."""
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()
        mock_engine._forecast_change_tracker = MagicMock()
        mock_engine._forecast_change_tracker._last_forecast_time = None

        with patch(
            "custom_components.localshift.state.machine.dt_util.now",
            return_value=dt_aware(2026, 1, 1, 0, 0, 0),
        ):
            state_machine._manual_override_set_at = dt_aware(2026, 1, 1, 0, 0, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        assert coordinator_data.manual_override is True


class TestEvaluateStateMachineCallbacks:
    """Coverage backfill: evaluate_state_machine's optional callback params."""

    @pytest.mark.asyncio
    async def test_calls_read_state_and_check_automation_ready_when_not_ready(
        self, state_machine, coordinator_data
    ):
        """read_state_func always runs inside the lock; check_automation_ready_func
        runs on every evaluation (issue #1228) and never warns itself, the state
        machine owns the one warning per outage; notify_func always runs in the
        finally block."""
        coordinator_data.automation_ready = False
        read_state = MagicMock()
        check_ready = MagicMock()
        notify = MagicMock()

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        await state_machine.evaluate_state_machine(
            coordinator_data,
            mock_engine,
            read_state_func=read_state,
            notify_func=notify,
            check_automation_ready_func=check_ready,
        )

        read_state.assert_called_once()
        check_ready.assert_called_once_with(coordinator_data, suppress_warning=True)
        notify.assert_called_once()


class TestUpdatePlanChargeEpoch:
    """Coverage backfill: the suppress-next-grant rebaseline branch."""

    def test_suppressed_grant_rebaselines_context_without_advancing_epoch(
        self, state_machine, coordinator_data
    ):
        """When a caller has barred the next grant, the plan-charge context is
        still rebaselined (so the NEXT real evaluation isn't judged against a
        stale one) but nothing is granted."""
        state_machine._suppress_plan_charge_grant = True
        state_machine._plan_charge_granted.add(BatteryMode.GRID_CHARGING.value)

        state_machine._update_plan_charge_epoch(coordinator_data, "ctx-1")

        assert state_machine._plan_charge_context == "ctx-1"
        assert state_machine._plan_charge_granted == set()


class TestClassifyGrantSource:
    """Coverage backfill: _classify_grant_source's malformed-context guard."""

    def test_malformed_context_returns_unknown(self, state_machine):
        """A context string that doesn't split into exactly 5 parts (should
        never happen in practice) falls back to 'unknown' rather than raising."""
        state_machine._last_evaluated_base = "a|b|c"
        result = state_machine._classify_grant_source("a|b|c|d|e")
        assert result == "unknown"


class TestFinalizeSuccessfulTransition:
    """Coverage backfill: decision-tracker recording on a wired-in tracker."""

    @pytest.mark.asyncio
    async def test_records_decision_when_tracker_present_and_not_dry_run(
        self,
        mock_battery_controller,
        mock_notification_service,
        mock_get_switch_state,
        mock_get_option,
        mock_entity_validator,
        coordinator_data,
    ):
        tracker = MagicMock()
        sm = StateMachine(
            mock_battery_controller,
            mock_notification_service,
            mock_get_switch_state,
            mock_get_option,
            mock_entity_validator,
            decision_tracker=tracker,
        )

        await sm._finalize_successful_transition(
            coordinator_data, BatteryMode.SELF_CONSUMPTION, BatteryMode.GRID_CHARGING
        )

        tracker.record_decision.assert_called_once_with(
            coordinator_data, BatteryMode.SELF_CONSUMPTION, BatteryMode.GRID_CHARGING
        )


class TestStateMachineInternalBranches:
    """Targeted branch tests for uncovered state machine helpers."""

    def test_tesla_override_sets_flags_on_first_detection(
        self, state_machine, coordinator_data
    ):
        """First Tesla override detection should set tracking flags."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        now = dt_aware(2026, 3, 1, 10, 0, 0)

        should_skip = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, now)
        )

        assert should_skip is True
        assert state_machine._tesla_override_detected is True
        assert state_machine._tesla_override_detected_at == now
        # First detection notifies exactly once.
        state_machine._notification_service.send_tesla_override_notification.assert_awaited_once()

    def test_tesla_override_cooldown_blocks_then_expires(
        self, state_machine, coordinator_data
    ):
        """Tesla override cooldown should block checks, then clear when elapsed."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        detected_at = dt_aware(2026, 3, 1, 10, 0, 0)

        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, detected_at)
        )

        coordinator_data.operation_mode = "autonomous"
        coordinator_data.backup_reserve = 20.0

        released_at = dt_aware(2026, 3, 1, 10, 5, 0)
        should_skip_during_cooldown = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, released_at)
        )

        assert should_skip_during_cooldown is True
        assert state_machine._tesla_override_detected is False
        assert state_machine._tesla_override_released_at == released_at

        after_cooldown = released_at + timedelta(minutes=31)
        should_skip_after_cooldown = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, after_cooldown)
        )

        assert should_skip_after_cooldown is False
        assert state_machine._tesla_override_released_at is None

    def test_tesla_override_corroborated_never_reprobes(
        self, state_machine, coordinator_data
    ):
        """A corroborated override (grid services ON) must never re-probe."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        coordinator_data.grid_services_active = True
        state_machine._execute_mode_transition = AsyncMock(return_value=True)

        detected_at = dt_aware(2026, 3, 1, 10, 0, 0)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, detected_at)
        )
        assert state_machine._tesla_override_corroborated is True

        # 31 minutes later — well past the probe interval — still no probe.
        later = detected_at + timedelta(minutes=31)
        should_skip = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, later)
        )
        assert should_skip is True
        state_machine._execute_mode_transition.assert_not_awaited()

    def test_tesla_override_uncorroborated_reprobes_and_releases(
        self, state_machine, coordinator_data
    ):
        """Uncorroborated override re-probes at the interval; success releases
        without cooldown."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        state_machine._execute_mode_transition = AsyncMock(return_value=True)

        detected_at = dt_aware(2026, 3, 1, 10, 0, 0)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, detected_at)
        )
        assert state_machine._tesla_override_corroborated is False

        # Before the interval: no probe.
        before = detected_at + timedelta(minutes=15)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, before)
        )
        state_machine._execute_mode_transition.assert_not_awaited()

        # At the interval: probe fires, succeeds, override released, no cooldown.
        at_interval = detected_at + timedelta(minutes=31)
        should_skip = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, at_interval)
        )
        state_machine._execute_mode_transition.assert_awaited_once()
        assert should_skip is False
        assert state_machine._tesla_override_detected is False
        assert state_machine._tesla_override_released_at is None

    def test_tesla_override_reprobe_failure_stays_yielded(
        self, state_machine, coordinator_data
    ):
        """A failed re-probe keeps yielding and resets the probe timer."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None
        state_machine._execute_mode_transition = AsyncMock(return_value=False)

        detected_at = dt_aware(2026, 3, 1, 10, 0, 0)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, detected_at)
        )

        at_interval = detected_at + timedelta(minutes=31)
        should_skip = asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, at_interval)
        )
        assert should_skip is True
        assert state_machine._tesla_override_detected is True
        state_machine._execute_mode_transition.assert_awaited_once()

        # Timer reset: the very next minute must not probe again.
        one_min_later = at_interval + timedelta(minutes=1)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, one_min_later)
        )
        state_machine._execute_mode_transition.assert_awaited_once()

    def test_tesla_override_corroboration_upgrades(
        self, state_machine, coordinator_data
    ):
        """An initially-uncorroborated override becomes corroborated when a
        signal later turns ON."""
        coordinator_data.operation_mode = "self_consumption"
        coordinator_data.backup_reserve = 80.0
        coordinator_data.grid_services_active = None
        coordinator_data.storm_watch_active = None

        detected_at = dt_aware(2026, 3, 1, 10, 0, 0)
        asyncio.run(
            state_machine._handle_tesla_override_state(coordinator_data, detected_at)
        )
        assert state_machine._tesla_override_corroborated is False

        coordinator_data.storm_watch_active = True
        asyncio.run(
            state_machine._handle_tesla_override_state(
                coordinator_data, detected_at + timedelta(minutes=1)
            )
        )
        assert state_machine._tesla_override_corroborated is True
        info = state_machine.get_tesla_override_info()
        assert info["active"] is True
        assert info["corroborated"] is True

    def test_record_transition_metrics_records_lag_and_trims_history(
        self, state_machine, coordinator_data
    ):
        """Transition metrics should record lag, cap history, and clear decision state."""
        base = dt_aware(2026, 3, 1, 10, 0, 0)
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.decision_mode = BatteryMode.GRID_CHARGING
        coordinator_data.decision_timestamp = base - timedelta(seconds=12)
        coordinator_data.soc = 50.0
        coordinator_data.battery_target_soc = 80.0
        coordinator_data.decision_lag_history = [
            {"command_lag": float(i)} for i in range(60)
        ]

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = base
            state_machine._record_transition_metrics(
                coordinator_data,
                BatteryMode.GRID_CHARGING,
                dry_run=False,
            )

        assert state_machine._last_successful_transition == base
        # No command completion recorded — falls back to transition time
        assert coordinator_data.decision_lag_seconds == 12.0
        assert len(coordinator_data.decision_lag_history) == 50
        assert coordinator_data.decision_timestamp is None
        assert coordinator_data.decision_mode is None
        # Issue #508: observable mode starts the physical response watch
        watch = coordinator_data.physical_response_watch
        assert watch is not None
        assert watch.expected_direction == "charging"
        assert watch.timeout_at == watch.decision_timestamp + timedelta(minutes=10)

    def test_set_commanded_mode_updates_mode_and_clears_timers(self, state_machine):
        """Direct commanded mode setter should clear pending desired timers."""
        state_machine._mode_desired_since[BatteryMode.PROACTIVE_EXPORT] = dt_aware(
            2026, 3, 1, 10, 0, 0
        )

        state_machine.set_commanded_mode(BatteryMode.BOOST_CHARGING)

        assert state_machine._commanded_mode == BatteryMode.BOOST_CHARGING
        assert state_machine._mode_desired_since == {}

    def test_should_skip_health_check_when_manual_override(
        self, state_machine, coordinator_data
    ):
        """Health check skip helper should skip during manual override."""
        coordinator_data.manual_override = True

        should_skip = asyncio.run(
            state_machine._should_skip_health_check(
                coordinator_data, dt_aware(2026, 3, 1, 10, 0, 0)
            )
        )

        assert should_skip is True

    @staticmethod
    def _run_soc_monitoring(state_machine, coordinator_data, caplog, mode, soc):
        """Run SOC monitoring at a 90% target; return the target-reached records."""

        def get_option(key, default):
            if key == CONF_BATTERY_TARGET:
                return 90.0
            return default

        state_machine._get_option = get_option
        state_machine._commanded_mode = mode
        coordinator_data.soc = soc

        with caplog.at_level(
            logging.INFO, logger="custom_components.localshift.state.machine"
        ):
            state_machine._log_soc_target_reached(coordinator_data)

        return [
            record.getMessage()
            for record in caplog.records
            if "reached battery target" in record.getMessage()
        ]

    def test_soc_monitoring_logs_when_target_reached_in_grid_charging(
        self, state_machine, coordinator_data, caplog
    ):
        """Issue #1065: the target-reached INFO line is a live production signal."""
        messages = self._run_soc_monitoring(
            state_machine, coordinator_data, caplog, BatteryMode.GRID_CHARGING, 90.0
        )

        assert messages == [
            "SOC 90.0% reached battery target 90% but remaining in "
            f"{BatteryMode.GRID_CHARGING.value} (optimizer control)"
        ]

    @pytest.mark.parametrize(
        ("mode", "soc"),
        [
            pytest.param(BatteryMode.GRID_CHARGING, 89.9, id="soc-below-target"),
            pytest.param(BatteryMode.GRID_CHARGING, None, id="soc-unknown"),
            pytest.param(BatteryMode.SELF_CONSUMPTION, 95.0, id="not-charging"),
        ],
    )
    def test_soc_monitoring_silent_when_target_not_reached(
        self, state_machine, coordinator_data, caplog, mode, soc
    ):
        """Issue #1065: no target-reached line below target or outside charging."""
        messages = self._run_soc_monitoring(
            state_machine, coordinator_data, caplog, mode, soc
        )

        assert messages == []


# =============================================================================
# ENTITY AVAILABILITY BLOCKING TESTS (Issue #161)
# =============================================================================


class TestEntityAvailabilityBlocking:
    """Tests for blocking mode transitions when required entities unavailable.

    Issue #161: When REQUIRED entities (prices, SOC, operation_mode) are
    unavailable, mode transitions should be blocked to prevent incorrect
    automation decisions.
    """

    def test_mode_transition_blocked_when_required_entity_unavailable(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Mode transition should be blocked when a required entity is unavailable."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        # Mock entity validator to report unavailable required entity
        mock_validator = MagicMock()
        mock_validator.should_allow_automation = MagicMock(return_value=False)
        state_machine.entity_validator = mock_validator

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should NOT have transitioned - should stay in SELF_CONSUMPTION
        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
        # Should not have issued any commands
        mock_battery_controller.set_force_charge.assert_not_called()

    def test_mode_transition_allowed_when_entities_healthy(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Mode transition should proceed when all required entities are healthy."""
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = (
            BatteryMode.SPIKE_DISCHARGE
        )  # Immediate transition

        # Mock entity validator to report all entities healthy
        mock_validator = MagicMock()
        mock_validator.should_allow_automation = MagicMock(return_value=True)
        state_machine.entity_validator = mock_validator

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should have transitioned to SPIKE_DISCHARGE
        assert state_machine._commanded_mode == BatteryMode.SPIKE_DISCHARGE
        # Should have issued the command
        mock_battery_controller.set_force_discharge.assert_called_once()

    def test_current_mode_maintained_when_entities_unavailable(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Current mode should be maintained when entities become unavailable.

        This tests the key requirement from #161: don't reset mode, maintain it.
        """
        # Start in GRID_CHARGING mode
        state_machine._commanded_mode = BatteryMode.GRID_CHARGING

        # Desired mode is different (e.g., SPIKE_DISCHARGE)
        coordinator_data.active_mode = BatteryMode.SPIKE_DISCHARGE

        # But entities are unavailable
        mock_validator = MagicMock()
        mock_validator.should_allow_automation = MagicMock(return_value=False)
        state_machine.entity_validator = mock_validator

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should STILL be in GRID_CHARGING (maintained, not reset)
        assert state_machine._commanded_mode == BatteryMode.GRID_CHARGING
        # Should not have issued any transition commands
        mock_battery_controller.set_force_discharge.assert_not_called()

    def test_blocked_transition_preserves_desired_timer(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """When transition is blocked, the desired mode timer should be preserved.

        This ensures proper debounce when entities become available again.
        """
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        # Mock entity validator to block automation
        mock_validator = MagicMock()
        mock_validator.should_allow_automation = MagicMock(return_value=False)
        state_machine.entity_validator = mock_validator

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # Set a timer for the desired mode
        state_machine._mode_desired_since[BatteryMode.GRID_CHARGING] = dt_aware(
            2020, 1, 1, 0, 0, 0
        )

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Timer should still be present (preserved for when entities become available)
        assert BatteryMode.GRID_CHARGING in state_machine._mode_desired_since


# =============================================================================
# RE-ENTRANT CALL PREVENTION TESTS
# =============================================================================


class TestReentrantCallPrevention:
    """Tests for re-entrant call prevention."""

    def test_in_mode_transition_flag(self, state_machine):
        """in_mode_transition property should reflect _in_mode_transition flag."""
        state_machine._in_mode_transition = True
        assert state_machine.in_mode_transition == True

        state_machine._in_mode_transition = False
        assert state_machine.in_mode_transition == False


# =============================================================================
# SKIP DEBOUNCE FLAG RESET TESTS (Issue #340)
# =============================================================================


class TestSkipDebounceFlagReset:
    """Tests for _skip_next_debounce flag reset behavior.

    Issue #340: The _skip_next_debounce flag was not being reset when
    desired == commanded, causing it to persist incorrectly across
    evaluation cycles and skip debounce on later transitions.
    """

    def test_skip_debounce_reset_when_no_change_needed(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """_skip_next_debounce should be reset when no transition is needed.

        This prevents the flag from persisting and incorrectly skipping
        debounce on a later transition.
        """
        # Simulate startup grace ending with skip_next_debounce set
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)  # Expired
        state_machine._skip_next_debounce = True  # Would be set by grace period ending

        # Mode matches - no transition needed
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Flag should be reset to False
        assert state_machine._skip_next_debounce == False

    def test_skip_debounce_not_persisting_across_evaluations(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Debounce should NOT be skipped on transitions after a 'no change' evaluation.

        This is the core regression test for Issue #340:
        1. Startup grace ends, skip_next_debounce = True
        2. First evaluation: desired == commanded, no transition
        3. Second evaluation: desired != commanded, should NOT skip debounce
        """
        # Step 1: Simulate startup grace ending
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)  # Expired

        # Step 2: First evaluation - no change needed
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 27, 9, 26, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Flag should be reset
        assert state_machine._skip_next_debounce == False

        # Step 3: Second evaluation - transition needed (PROACTIVE_EXPORT has 2-min debounce)
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT

        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            # First call starts debounce
            mock_now.return_value = dt_aware(2026, 2, 27, 9, 30, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Should NOT have transitioned yet - debounce should be active
        mock_battery_controller.set_proactive_export.assert_not_called()

        # Should have started debounce timer
        assert BatteryMode.PROACTIVE_EXPORT in state_machine._mode_desired_since

    def test_skip_debounce_works_for_actual_first_transition(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Skip debounce should work correctly for the actual first transition.

        When startup grace ends and there IS a mismatch, debounce should be skipped.
        """
        # Simulate startup grace ending
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)  # Expired

        # Hardware is in SELF_CONSUMPTION but desired is different
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.SPIKE_DISCHARGE  # Immediate mode

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, mock_engine))

        # Should have transitioned immediately (skip_next_debounce was True)
        mock_battery_controller.set_force_discharge.assert_called_once()

        # Flag should now be False
        assert state_machine._skip_next_debounce == False


class TestDecisionFingerprint:
    """Test fingerprint generation for gating mode transitions.

    Issue #622: Mode transitions are gated on price changes to prevent
    oscillation when optimizer re-runs with stable prices.
    """

    def test_fingerprint_includes_general_price(self, state_machine, coordinator_data):
        """Fingerprint changes when general_price changes."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        fp1 = state_machine._get_decision_fingerprint(coordinator_data)

        coordinator_data.general_price = 0.30
        fp2 = state_machine._get_decision_fingerprint(coordinator_data)

        assert fp1 != fp2
        assert "0.2500" in fp1
        assert "0.3000" in fp2

    def test_fingerprint_includes_feed_in_price(self, state_machine, coordinator_data):
        """Fingerprint changes when feed_in_price changes."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        fp1 = state_machine._get_decision_fingerprint(coordinator_data)

        coordinator_data.feed_in_price = 0.10
        fp2 = state_machine._get_decision_fingerprint(coordinator_data)

        assert fp1 != fp2
        assert "0.0800" in fp1
        assert "0.1000" in fp2

    def test_fingerprint_includes_spike(self, state_machine, coordinator_data):
        """Fingerprint changes when price_spike changes."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        fp1 = state_machine._get_decision_fingerprint(coordinator_data)

        coordinator_data.price_spike = True
        fp2 = state_machine._get_decision_fingerprint(coordinator_data)

        assert fp1 != fp2
        assert "|False" in fp1
        assert "|True" in fp2

    def test_fingerprint_returns_none_if_general_price_missing(
        self, state_machine, coordinator_data
    ):
        """Returns None when general_price is unavailable."""
        coordinator_data.general_price = None
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        assert state_machine._get_decision_fingerprint(coordinator_data) is None

    def test_fingerprint_returns_none_if_feed_in_price_missing(
        self, state_machine, coordinator_data
    ):
        """Returns None when feed_in_price is unavailable."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = None
        coordinator_data.price_spike = False

        assert state_machine._get_decision_fingerprint(coordinator_data) is None

    def test_fingerprint_stable_with_same_prices(self, state_machine, coordinator_data):
        """Same prices produce same fingerprint."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        fp1 = state_machine._get_decision_fingerprint(coordinator_data)
        fp2 = state_machine._get_decision_fingerprint(coordinator_data)

        assert fp1 == fp2
        # #622 gate replacement: fingerprint now enumerates the full discrete
        # decision context: buy|sell|spike|dw_active|soc_floor_breached, plus the
        # plan-charge epoch (2026-07-27 pre-charge incident — the plan is itself a
        # decision input; the epoch is 0 until a wanted charge is starved).
        assert fp1 == "0.2500|0.0800|False|False|False|0|0"


class TestModeTransitionGating:
    """Test that mode decisions are gated on the decision-context fingerprint.

    #622 gate replacement: the decision token is consumed at evaluation time
    (in _apply_decision_token), and the facade pins active_mode when frozen.
    The state machine no longer gates transitions itself — it only converges
    toward the decided mode.
    """

    @pytest.mark.asyncio
    async def test_token_consumed_at_evaluation(
        self,
        state_machine,
        coordinator_data,
        computation_engine,
    ):
        """First evaluation with a price consumes the token (stores fingerprint)."""
        # Set up data with prices and a different desired mode
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False
        # Set desired mode different from commanded mode (which is SELF_CONSUMPTION)
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        # First evaluation: decision allowed, fingerprint stored
        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )

        # The token was consumed by the evaluation itself: the fingerprint is
        # now stored (this only happens on a decision-allowed evaluation).
        fingerprint = state_machine._get_decision_fingerprint(coordinator_data)
        assert fingerprint is not None
        assert state_machine._last_evaluated_fingerprint == fingerprint
        # FIX 1 (transience guarantee): even though this evaluation GRANTED a
        # token, the flag is reset to False in the evaluate finally block so it
        # cannot leak True into the out-of-lock recompute.
        assert coordinator_data.mode_decision_allowed is False

    @pytest.mark.asyncio
    async def test_second_eval_same_price_is_frozen(
        self,
        state_machine,
        coordinator_data,
        computation_engine,
    ):
        """A second evaluation with unchanged context is frozen (no new token).

        This is the deferred-redemption kill: the first eval consumes the token,
        and the second eval on the same context yields mode_decision_allowed=False
        regardless of what the plan would do.
        """
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )
        # First eval granted a token (it stored a non-None fingerprint). The
        # flag itself is transient (FIX 1) and already reset to False here.
        first_fp = state_machine._last_evaluated_fingerprint
        assert first_fp is not None
        assert coordinator_data.mode_decision_allowed is False

        # Second evaluation, same prices: frozen, fingerprint unchanged.
        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )
        assert coordinator_data.mode_decision_allowed is False
        assert state_machine._last_evaluated_fingerprint == first_fp

    @pytest.mark.asyncio
    async def test_first_evaluation_allows_transition(
        self,
        state_machine,
        coordinator_data,
        computation_engine,
        mock_battery_controller,
    ):
        """First evaluation (fingerprint=None) always allows transition."""
        # Set up data with prices
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False
        coordinator_data.active_mode = BatteryMode.GRID_CHARGING

        # Skip debounce for first transition after startup grace
        state_machine._skip_next_debounce = True

        # First evaluation should allow transition
        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )

        # Mode transition should proceed on first evaluation
        mock_battery_controller.set_force_charge.assert_called_once()

    @pytest.mark.asyncio
    async def test_health_check_runs_even_if_price_unchanged(
        self,
        state_machine,
        coordinator_data,
        computation_engine,
        mock_battery_controller,
    ):
        """Health checks run regardless of fingerprint."""
        # Set up data with prices and same mode (no transition needed)
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION

        # First evaluation
        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )

        # Reset mock
        mock_battery_controller.verify_current_state.reset_mock()

        # Second evaluation with same prices, same mode
        await state_machine.evaluate_state_machine(
            coordinator_data,
            computation_engine,
        )

        # Health check (verify_current_state) should still be called
        mock_battery_controller.verify_current_state.assert_called()

    def test_debounce_completes_with_stable_prices(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
    ):
        """Debounce timer completes even when prices unchanged.

        Issue #622: PROACTIVE_EXPORT has 2-minute debounce. If prices are
        stable during the debounce period, the transition should still complete
        once debounce is satisfied.
        """
        import asyncio
        from unittest.mock import MagicMock, patch

        # Set up data with prices
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.price_spike = False

        # Start in SELF_CONSUMPTION, desire PROACTIVE_EXPORT
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.active_mode = BatteryMode.PROACTIVE_EXPORT

        mock_engine = MagicMock()
        mock_engine.compute_derived_values = MagicMock()

        # First evaluation: starts debounce (PROACTIVE_EXPORT has 2-min debounce)
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 0, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Should NOT have transitioned yet (debounce started)
        mock_battery_controller.set_proactive_export.assert_not_called()

        # Verify debounce timer started
        assert BatteryMode.PROACTIVE_EXPORT in state_machine._mode_desired_since

        # Reset mock
        mock_battery_controller.set_proactive_export.reset_mock()

        # Second evaluation: 1 minute later, prices UNCHANGED
        # Debounce should continue (not restart) even though price unchanged
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 1, 0)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # Should NOT have transitioned yet (1 min < 2 min debounce)
        mock_battery_controller.set_proactive_export.assert_not_called()

        # Third evaluation: 2+ minutes later, prices STILL UNCHANGED
        # Debounce should now be satisfied and transition should happen
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = dt_aware(2026, 2, 16, 16, 2, 1)
            asyncio.run(
                state_machine.evaluate_state_machine(coordinator_data, mock_engine)
            )

        # NOW transition should have happened despite unchanged prices
        mock_battery_controller.set_proactive_export.assert_called_once()


# =============================================================================
# #622 GATE REPLACEMENT — DECISION-TOKEN ARCHITECTURE
# =============================================================================
# These tests exercise the once-per-decision-context invariant: the optimizer
# may select a *new* mode only when the discrete decision context changes; the
# state machine always converges hardware toward the already-decided mode.


class FakeFacadeEngine:
    """Computation-engine stub that mimics the real optimizer-facade contract.

    Real flow: compute_derived_values() → facade._assign_active_mode() pins
    data.active_mode when data.mode_decision_allowed is False, and re-decides it
    (to whatever the plan wants) only when True. This stub reproduces exactly
    that pin/commit behaviour so the state machine can be driven through the
    knife-edge without the full optimizer.
    """

    def __init__(self, plan_mode: BatteryMode) -> None:
        # The mode the "plan" currently wants (the oscillating knife-edge value).
        self.plan_mode = plan_mode
        # The value of data.mode_decision_allowed observed on the LAST call.
        # The flag is transient (reset in the evaluate finally block), so a test
        # cannot read it after evaluate_state_machine returns — it captures the
        # in-lock value here instead.
        self.last_decision_allowed: bool | None = None

    def compute_derived_values(self, data) -> None:
        self.last_decision_allowed = data.mode_decision_allowed
        if data.mode_decision_allowed:
            # Allowed: the facade commits the fresh plan mode.
            if self.plan_mode != data.active_mode:
                data.decision_timestamp = dt_aware(2026, 2, 16, 16, 0, 0)
                data.decision_mode = self.plan_mode
            data.active_mode = self.plan_mode
            data.debug_plan_mode_pending = None
        else:
            # Frozen: pin active_mode, surface the would-be plan mode.
            data.debug_plan_mode_pending = (
                self.plan_mode.value if self.plan_mode != data.active_mode else None
            )


class TestDecisionTokenInvariant:
    """THE INVARIANT TEST plus the exception/bypass coverage (#622 replacement)."""

    def _run(self, state_machine, data, engine):
        asyncio.run(state_machine.evaluate_state_machine(data, engine))

    def test_invariant_transitions_le_distinct_fingerprints(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Knife-edge: many evals across price intervals, plan oscillating every
        eval; executed transitions must be ≤ distinct fingerprint values.
        """
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        # Real engine decisions are immediate-debounce modes so a granted token
        # transitions on the same tick.
        engine = FakeFacadeEngine(BatteryMode.GRID_CHARGING)

        transitions = []
        original = state_machine._execute_mode_transition

        async def _counting(data, target):
            result = await original(data, target)
            if result:
                transitions.append(target)
            return result

        state_machine._execute_mode_transition = _counting

        # 4 price intervals, ~6 evals each (tick + coalesce cadence). Each eval
        # the plan oscillates between two immediate modes.
        prices = [
            0.25,
            0.25,
            0.25,
            0.30,
            0.30,
            0.30,
            0.20,
            0.20,
            0.20,
            0.40,
            0.40,
            0.40,
        ]
        oscillate = [BatteryMode.GRID_CHARGING, BatteryMode.SPIKE_DISCHARGE]
        distinct_fps = set()
        for i, price in enumerate(prices):
            coordinator_data.general_price = price
            coordinator_data.price_spike = False
            engine.plan_mode = oscillate[i % 2]
            self._run(state_machine, coordinator_data, engine)
            # Collect the fingerprint the machine actually SPENT a token on
            # (post-eval), not a pre-eval sample: the plan-charge epoch is
            # advanced inside _apply_decision_token, so a pre-eval sample would
            # read the context one update early.
            distinct_fps.add(state_machine._last_evaluated_fingerprint)

        # The crown jewel: at most one transition per distinct decision context.
        assert len(transitions) <= len(distinct_fps)
        # And concretely: 4 distinct prices plus the 2 plan-charge rising edges
        # they starve → 6 contexts, so ≤ 6 transitions across 12 evals, not ~12.
        # The 2 extra contexts are the plan-change trigger doing its job: on two
        # frozen ticks the plan wanted to START grid charging while a non-charge
        # mode was committed and SOC was below target (2026-07-27 incident). The
        # trigger is one-directional and its epoch is monotone, so it can add at
        # most one context per (price context × new wanted-charge mode).
        assert len(distinct_fps) == 6
        # Guard against a vacuous pass: the knife-edge MUST have driven some
        # transitions (otherwise the invariant is trivially satisfied).
        assert len(transitions) >= 1

    def test_token_flag_reset_after_granting_evaluation(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """FIX 1 test (a): after an evaluation that GRANTED a token, the
        transient flag is reset to False (it cannot leak True)."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.GRID_CHARGING)

        self._run(state_machine, coordinator_data, engine)

        # The evaluation observed an allowed decision in-lock...
        assert engine.last_decision_allowed is True
        # ...but the flag is reset to False once the evaluation completes.
        assert coordinator_data.mode_decision_allowed is False

    def test_out_of_lock_recompute_cannot_commit_ungated_mode(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """FIX 1 test (b) — the invariant-leak scenario: an evaluation grants a
        token (price change), then the OUT-OF-LOCK recompute runs the engine's
        compute_derived_values(data) directly with the plan now preferring a
        different mode. Because the flag was reset, active_mode is held (pinned)
        and decision_timestamp is not written.
        """
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # In-lock evaluation grants a token; plan == current so no mode change.
        self._run(state_machine, coordinator_data, engine)
        assert coordinator_data.mode_decision_allowed is False
        coordinator_data.decision_timestamp = None

        # Out-of-lock recompute: the plan now prefers a DIFFERENT mode. This
        # mirrors coordinator.async_recompute_and_evaluate's pre-lock
        # _compute_derived_values call, which must see the flag frozen at False.
        engine.plan_mode = BatteryMode.GRID_CHARGING
        engine.compute_derived_values(coordinator_data)

        assert coordinator_data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert coordinator_data.decision_timestamp is None
        assert (
            coordinator_data.debug_plan_mode_pending == BatteryMode.GRID_CHARGING.value
        )

    def test_frozen_eval_pins_mode_no_decision_timestamp(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Same fingerprint, plan flips → no transition, active_mode pinned, no
        decision_timestamp write."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # First eval: decision allowed, mode stays SELF_CONSUMPTION (plan == current).
        self._run(state_machine, coordinator_data, engine)
        coordinator_data.decision_timestamp = None

        # Plan flips on the SAME price — must be frozen.
        engine.plan_mode = BatteryMode.GRID_CHARGING
        mock_battery_controller.set_force_charge.reset_mock()
        self._run(state_machine, coordinator_data, engine)

        assert coordinator_data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert coordinator_data.decision_timestamp is None
        assert (
            coordinator_data.debug_plan_mode_pending == BatteryMode.GRID_CHARGING.value
        )
        mock_battery_controller.set_force_charge.assert_not_called()

    def test_deferred_token_kill(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Price change with a stable plan, then plan flips at next tick with the
        same price → NO transition (the original deferred-redemption bug)."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION

        # Tick 1: price changes, plan stable (stays SELF_CONSUMPTION). Token spent
        # by the evaluation, no transition.
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)
        self._run(state_machine, coordinator_data, engine)
        mock_battery_controller.set_force_charge.reset_mock()

        # Tick 2: SAME price, plan now flips to GRID_CHARGING. Under the old gate
        # the stale token would be redeemed here. Now: frozen, no transition.
        engine.plan_mode = BatteryMode.GRID_CHARGING
        self._run(state_machine, coordinator_data, engine)

        assert coordinator_data.active_mode == BatteryMode.SELF_CONSUMPTION
        mock_battery_controller.set_force_charge.assert_not_called()

    def test_none_price_never_grants_transition(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """price → None must never grant. The restored price then grants exactly
        one decision, because the plan's starved charge advanced the epoch."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # Tick 1: establish context, plan stable.
        self._run(state_machine, coordinator_data, engine)
        stored_fp = state_machine._last_evaluated_fingerprint

        # Tick 2: price unavailable (None) + plan flips. None must freeze and must
        # NOT overwrite the stored fingerprint — this is the assertion the test
        # exists for and it is unchanged by the plan-change trigger.
        coordinator_data.general_price = None
        engine.plan_mode = BatteryMode.GRID_CHARGING
        self._run(state_machine, coordinator_data, engine)
        assert coordinator_data.mode_decision_allowed is False
        assert state_machine._last_evaluated_fingerprint == stored_fp
        mock_battery_controller.set_force_charge.assert_not_called()

        # Tick 3: the price returns unchanged, but tick 2 left a starved charge
        # pending (debug_plan_mode_pending=grid_charging). FIX 1: that is a
        # genuine context change, so this tick grants EXACTLY ONE decision and
        # the plan's charge finally commits (2026-07-27 incident).
        coordinator_data.general_price = 0.25
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is True
        assert coordinator_data.active_mode == BatteryMode.GRID_CHARGING
        mock_battery_controller.set_force_charge.assert_called_once()

        # Tick 4: same price, disagreement resolved → frozen again (the epoch is
        # monotone, so the resolution does not grant a second decision).
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is False
        mock_battery_controller.set_force_charge.assert_called_once()

    def test_none_price_never_grants_transition_non_charge_plan(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """Sibling of the above with a NON-charge pending mode: the plan-change
        trigger is one-directional, so the restored price stays frozen — the
        original 'None never grants' behaviour, preserved verbatim."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # Tick 1: establish context, plan stable.
        self._run(state_machine, coordinator_data, engine)
        stored_fp = state_machine._last_evaluated_fingerprint

        # Tick 2: price unavailable (None) + plan flips to a non-charge mode.
        coordinator_data.general_price = None
        engine.plan_mode = BatteryMode.SPIKE_DISCHARGE
        self._run(state_machine, coordinator_data, engine)
        assert coordinator_data.mode_decision_allowed is False
        assert state_machine._last_evaluated_fingerprint == stored_fp
        mock_battery_controller.set_force_discharge.assert_not_called()

        # Tick 3: same price returns — still frozen (no context change).
        coordinator_data.general_price = 0.25
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is False
        mock_battery_controller.set_force_discharge.assert_not_called()

        # Tick 4: genuinely new price — exactly one decision.
        coordinator_data.general_price = 0.40
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is True
        assert coordinator_data.active_mode == BatteryMode.SPIKE_DISCHARGE
        mock_battery_controller.set_force_discharge.assert_called_once()

    def test_spike_onset_grants_one_decision(self, state_machine, coordinator_data):
        """price_spike False→True is a context change → one decision."""
        coordinator_data.general_price = 0.25
        coordinator_data.price_spike = False
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)
        self._run(state_machine, coordinator_data, engine)

        coordinator_data.price_spike = True
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is True

        # Same spike state → frozen.
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is False

    def test_dw_active_flip_grants_one_decision(self, state_machine, coordinator_data):
        """demand_window_active flip is a context change → one decision."""
        coordinator_data.general_price = 0.25
        coordinator_data.demand_window_active = False
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)
        self._run(state_machine, coordinator_data, engine)

        coordinator_data.demand_window_active = True
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is True

        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is False

    def test_soc_floor_breach_flip_grants_one_decision(
        self, state_machine, coordinator_data, mock_get_option
    ):
        """soc < minimum_target_soc flip is a context change → one decision."""
        # mock_get_option returns the default for minimum_target_soc, which is
        # the canonical DEFAULT_MINIMUM_TARGET_SOC (= 20). We cross the floor
        # inside the 10-20 band (25 → 15) so this test would catch a regression
        # to the old hardcoded default of 10.0.
        coordinator_data.general_price = 0.25
        coordinator_data.soc = 25.0
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)
        self._run(state_machine, coordinator_data, engine)

        # Drop SOC below the floor (20) but above the old wrong default (10).
        coordinator_data.soc = 15.0
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is True

        # Still below floor, same context → frozen.
        self._run(state_machine, coordinator_data, engine)
        assert engine.last_decision_allowed is False


class TestConvergeWhileFrozen:
    """Frozen evaluations still converge hardware toward the decided mode."""

    def _run(self, state_machine, data, engine, now):
        with patch(
            "custom_components.localshift.state.machine.dt_util.now"
        ) as mock_now:
            mock_now.return_value = now
            asyncio.run(state_machine.evaluate_state_machine(data, engine))

    def test_proactive_export_debounce_completes_across_frozen_evals(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """A PROACTIVE_EXPORT debounce started on an allowed eval completes across
        subsequent frozen evals (debounce progression is convergence)."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.PROACTIVE_EXPORT)

        # Tick 1 (allowed): decision = PROACTIVE_EXPORT, debounce starts.
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 0, 0)
        )
        mock_battery_controller.set_proactive_export.assert_not_called()
        assert BatteryMode.PROACTIVE_EXPORT in state_machine._mode_desired_since

        # Tick 2 (frozen, same price): still converging toward decided mode.
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 1, 0)
        )
        assert coordinator_data.mode_decision_allowed is False
        mock_battery_controller.set_proactive_export.assert_not_called()

        # Tick 3 (frozen): debounce satisfied → transition completes.
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 2, 1)
        )
        mock_battery_controller.set_proactive_export.assert_called_once()
        assert state_machine._commanded_mode == BatteryMode.PROACTIVE_EXPORT

    def test_failed_transition_retries_across_frozen_evals(
        self, state_machine, coordinator_data, mock_battery_controller
    ):
        """A failed command retries toward the decided mode on later frozen evals."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.GRID_CHARGING)

        # First the command fails.
        mock_battery_controller.set_force_charge = AsyncMock(return_value=False)
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 0, 0)
        )
        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION

        # Next eval is frozen (same price), but the command now succeeds — the
        # state machine retries toward the decided mode without a fresh token.
        mock_battery_controller.set_force_charge = AsyncMock(return_value=True)
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 1, 0)
        )
        assert coordinator_data.mode_decision_allowed is False
        assert state_machine._commanded_mode == BatteryMode.GRID_CHARGING

    def test_validator_blocked_then_unblocked_retries_without_fresh_token(
        self,
        state_machine,
        coordinator_data,
        mock_battery_controller,
        mock_entity_validator,
    ):
        """A validator-blocked transition retries on a later frozen eval once the
        validator allows it — and a DIFFERENT desired mode while frozen does NOT
        execute (active_mode is pinned to the decided mode)."""
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.GRID_CHARGING)

        # Validator blocks the first (allowed) transition.
        mock_entity_validator.should_allow_automation.return_value = False
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 0, 0)
        )
        assert state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION

        # While still frozen, the plan tries to flip to a DIFFERENT mode. Because
        # active_mode is pinned to the decided GRID_CHARGING, the machine never
        # converges toward SPIKE_DISCHARGE.
        engine.plan_mode = BatteryMode.SPIKE_DISCHARGE
        mock_entity_validator.should_allow_automation.return_value = True
        self._run(
            state_machine, coordinator_data, engine, dt_aware(2026, 2, 16, 16, 1, 0)
        )
        assert coordinator_data.mode_decision_allowed is False
        # Converged toward the DECIDED mode (GRID_CHARGING), not the frozen plan.
        assert state_machine._commanded_mode == BatteryMode.GRID_CHARGING
        mock_battery_controller.set_force_discharge.assert_not_called()


class TestDecisionTokenUsesFingerprintMethod:
    """#1070: the token calls ``_get_decision_fingerprint``, not an inline copy.

    The method had test references and no production caller, the shape that hid
    #959 and #968: tests exercising a method the running code never reached.
    """

    def test_token_stores_what_the_method_returns(
        self, state_machine, coordinator_data
    ):
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08

        with patch.object(
            state_machine, "_get_decision_fingerprint", return_value="sentinel"
        ) as fingerprint:
            state_machine._apply_decision_token(coordinator_data)

        fingerprint.assert_called_once_with(coordinator_data)
        assert state_machine._last_evaluated_fingerprint == "sentinel"
        assert coordinator_data.mode_decision_allowed is True

    def test_token_fingerprint_carries_the_epoch_advanced_by_the_same_evaluation(
        self, state_machine, coordinator_data
    ):
        """The method is called after the epoch updates, so a plan-charge grant
        is fingerprinted with the epoch it was granted on."""
        coordinator_data.general_price = 0.25
        coordinator_data.feed_in_price = 0.08
        coordinator_data.active_mode = BatteryMode.SELF_CONSUMPTION
        coordinator_data.soc = 50.0
        state_machine._apply_decision_token(coordinator_data)
        assert state_machine._last_evaluated_fingerprint.endswith("|0|0")

        # Same prices, and the plan now wants to start charging.
        coordinator_data.debug_plan_mode_pending = BatteryMode.GRID_CHARGING.value
        state_machine._apply_decision_token(coordinator_data)

        assert state_machine._plan_charge_epoch == 1
        assert state_machine._last_evaluated_fingerprint.endswith("|1|0")
        assert coordinator_data.mode_decision_allowed is True
        assert coordinator_data.mode_decision_plan_charge_only is True


class TestInvalidateDecisionFingerprint:
    """Deliberate re-decision points (#622 gate replacement)."""

    def test_invalidate_grants_next_decision(self, state_machine, coordinator_data):
        """After invalidate_decision_fingerprint, the next eval decides even with
        an unchanged price."""
        coordinator_data.general_price = 0.25
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))

        # Same price → would normally be frozen.
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert engine.last_decision_allowed is False

        # Invalidate → next eval is an allowed decision.
        state_machine.invalidate_decision_fingerprint("config change")
        assert state_machine._last_evaluated_fingerprint is None
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert engine.last_decision_allowed is True

    def test_manual_override_timeout_invalidates_fingerprint(
        self, state_machine, coordinator_data
    ):
        """FIX 2: after the manual-override auto-timeout clears the override, the
        NEXT evaluation with UNCHANGED prices is decision-allowed and the
        optimizer mode commits — not pinned at MANUAL until the next price
        change.
        """
        state_machine._commanded_mode = BatteryMode.MANUAL
        coordinator_data.active_mode = BatteryMode.MANUAL
        coordinator_data.manual_override = True
        coordinator_data.general_price = 0.25
        # Override set long ago → beyond the default 24h timeout.
        state_machine._manual_override_set_at = dt_aware(2020, 1, 1, 0, 0, 0)

        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # Eval 1: timeout fires, clears the override AND invalidates the
        # fingerprint. (The token for this eval was already spent before the
        # timeout handler ran, so the invalidation takes effect next tick.)
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert coordinator_data.manual_override is False
        assert state_machine._last_evaluated_fingerprint is None

        # Eval 2: prices UNCHANGED, yet the optimizer mode commits because the
        # fingerprint was invalidated — without FIX 2 this would stay frozen
        # (pinned at MANUAL) until a genuine price change.
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert engine.last_decision_allowed is True
        assert coordinator_data.active_mode == BatteryMode.SELF_CONSUMPTION

    def test_startup_grace_end_invalidates_fingerprint(
        self, state_machine, coordinator_data
    ):
        """A token burned during startup grace (e.g. while the safety gate was
        still blocking, committing the SC fallback) must not pin that fallback
        after grace ends: grace-end invalidates the fingerprint so the next
        evaluation re-decides from the now-populated inputs.
        """
        coordinator_data.general_price = 0.25
        coordinator_data.automation_ready = True
        engine = FakeFacadeEngine(BatteryMode.SELF_CONSUMPTION)

        # Eval 1 DURING grace: the token is consumed (decision allowed) even
        # though _evaluate_core returns early on the grace check.
        state_machine.set_startup_grace(grace_seconds=60)
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert engine.last_decision_allowed is True
        assert state_machine._last_evaluated_fingerprint is not None

        # Grace expires → eval 2 hits the grace-end branch, which invalidates.
        state_machine._startup_grace_until = dt_aware(2020, 1, 1, 0, 0, 0)
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert state_machine._last_evaluated_fingerprint is None

        # Eval 3: prices UNCHANGED, yet decision-allowed — the plan can replace
        # the fallback committed during grace instead of staying frozen until
        # the next genuine price change.
        engine.plan_mode = BatteryMode.GRID_CHARGING
        asyncio.run(state_machine.evaluate_state_machine(coordinator_data, engine))
        assert engine.last_decision_allowed is True
        assert coordinator_data.active_mode == BatteryMode.GRID_CHARGING


# =============================================================================
# GRID CHARGING LEFT ON WHILE LOCALSHIFT IS NOT IN CONTROL (Issue #1211)
# =============================================================================


class TestGridChargingUnattendedAlert:
    """One notification when grid charging stays on 15 min unattended (#1211)."""

    _arm_listener = TestGridChargingListenerCooldown._arm
    _make_event = TestGridChargingListener._make_event
    _patch_track = TestGridChargingListener._patch_track
    _MACHINE_TRACK = TestGridChargingListener._MACHINE_TRACK
    _ENTITY = TestGridChargingListenerCooldown._ENTITY
    _MACHINE_CALL_LATER = TestGridChargingListenerCooldown._MACHINE_CALL_LATER
    _MACHINE_NOW = TestGridChargingListenerCooldown._MACHINE_NOW

    @pytest.fixture
    def alerts(self, mock_notification_service):
        alerts = AsyncMock()
        mock_notification_service.send_grid_charging_unattended_notification = alerts
        return alerts

    @pytest.fixture
    def arm(self, state_machine, mock_hass, mock_battery_controller, monkeypatch):
        """Arm the listener; returns (callback, timers, switches)."""

        def _arm(*, start_state=None, **switches):
            states = {"automation_enabled": True, "dry_run": False, **switches}
            state_machine._get_switch_state = lambda key: states.get(key, False)
            state_machine._in_mode_transition = True  # keep the revert path out
            mock_hass.states = MagicMock()
            mock_hass.states.get.return_value = (
                MagicMock(state=start_state) if start_state else None
            )
            captured, _, _ = self._arm_listener(
                state_machine, mock_hass, mock_battery_controller, monkeypatch
            )
            return captured["callback"], captured["unattended"], states

        return _arm

    def _on(self, callback, state="on"):
        callback(self._make_event(state))

    @staticmethod
    async def _fire(timers):
        timers[-1]["action"](None)
        for _ in range(3):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_alert_fires_after_15_minutes_when_automation_off(self, arm, alerts):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        assert [t["delay"] for t in timers] == [15 * 60]
        alerts.assert_not_called()
        await self._fire(timers)
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_alert_fires_in_dry_run(self, arm, alerts):
        callback, timers, _ = arm(dry_run=True)
        self._on(callback)
        await self._fire(timers)
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_alert_fires_during_tesla_override(self, arm, state_machine, alerts):
        callback, timers, _ = arm()
        state_machine._tesla_override_detected = True
        self._on(callback)
        await self._fire(timers)
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_alert_while_localshift_is_in_control(self, arm, alerts):
        callback, timers, _ = arm()
        self._on(callback)
        await self._fire(timers)
        alerts.assert_not_called()
        # Still on and unresolved: re-checked in case control is lost.
        assert [t["delay"] for t in timers] == [15 * 60, 15 * 60]

    @pytest.mark.asyncio
    async def test_control_lost_later_in_episode_alerts_on_next_check(
        self, arm, alerts
    ):
        callback, timers, switches = arm()
        self._on(callback)
        await self._fire(timers)
        switches["automation_enabled"] = False
        await self._fire(timers)
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unavailable_blip_neither_restarts_nor_cancels_timer(
        self, arm, alerts
    ):
        callback, timers, _ = arm(automation_enabled=False)
        for state in ("on", "unavailable", "on"):
            self._on(callback, state)
        assert len(timers) == 1
        timers[0]["cancel"].assert_not_called()
        await self._fire(timers)
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_one_alert_per_episode_and_blip_does_not_rearm(self, arm, alerts):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        await self._fire(timers)
        self._on(callback, "unavailable")
        self._on(callback)
        assert len(timers) == 1
        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_real_off_ends_episode_and_next_on_starts_a_new_one(
        self, arm, alerts
    ):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        await self._fire(timers)
        self._on(callback, "off")
        self._on(callback)
        assert len(timers) == 2
        await self._fire(timers)
        assert alerts.await_count == 2

    @pytest.mark.asyncio
    async def test_off_before_15_minutes_cancels_the_timer(self, arm, alerts):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        self._on(callback, "off")
        timers[0]["cancel"].assert_called_once()
        alerts.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_alert_after_the_machine_is_stopped(
        self, arm, state_machine, alerts
    ):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        state_machine.stop()
        await self._fire(timers)
        alerts.assert_not_called()

    def test_timer_starts_at_startup_when_already_on(self, arm):
        _, timers, _ = arm(start_state="on")
        assert [t["delay"] for t in timers] == [15 * 60]

    @pytest.mark.parametrize("start_state", [None, "off", "unavailable"])
    def test_no_timer_at_startup_unless_on(self, arm, start_state):
        _, timers, _ = arm(start_state=start_state)
        assert timers == []

    def test_stopping_the_listener_cancels_the_timer(self, arm, state_machine):
        _, timers, _ = arm(start_state="on")
        state_machine.stop_grid_charging_listener()
        timers[0]["cancel"].assert_called_once()

    @pytest.mark.asyncio
    async def test_alert_never_writes_to_the_battery(
        self, arm, alerts, mock_hass, mock_battery_controller
    ):
        callback, timers, _ = arm(automation_enabled=False)
        self._on(callback)
        await self._fire(timers)
        mock_hass.services.async_call.assert_not_called()
        mock_battery_controller.set_self_consumption.assert_not_called()


class TestGridChargingDefenceInManual:
    """Issue #1216: a manual non-charge pick still means "never grid charge".

    A manual pick turns automation off, so the commanded mode becomes MANUAL
    and the listener used to skip it. It now corrects a reversion in MANUAL
    when the picked mode does not charge from the grid, with the same guard and
    back-off as under automation.
    """

    _arm_listener = TestGridChargingListenerCooldown._arm
    _flip = TestGridChargingListenerCooldown._flip
    _make_event = TestGridChargingListener._make_event
    _patch_track = TestGridChargingListener._patch_track
    _MACHINE_TRACK = TestGridChargingListener._MACHINE_TRACK
    _ENTITY = TestGridChargingListenerCooldown._ENTITY
    _MACHINE_CALL_LATER = TestGridChargingListenerCooldown._MACHINE_CALL_LATER
    _MACHINE_NOW = TestGridChargingListenerCooldown._MACHINE_NOW

    NON_CHARGE = [
        BatteryMode.SELF_CONSUMPTION,
        BatteryMode.SPIKE_DISCHARGE,
        BatteryMode.PROACTIVE_EXPORT,
    ]
    CHARGING = [BatteryMode.GRID_CHARGING, BatteryMode.BOOST_CHARGING]

    @pytest.fixture
    def armed(self, state_machine, mock_hass, mock_battery_controller, monkeypatch):
        """Listener registered, automation off, dry run off, no mode picked yet."""
        states = {"automation_enabled": False, "dry_run": False}
        state_machine._get_switch_state = lambda key: states.get(key, False)
        mock_hass.states = MagicMock()
        mock_hass.states.get.return_value = None
        captured, scheduled, clock = self._arm_listener(
            state_machine, mock_hass, mock_battery_controller, monkeypatch
        )
        state_machine._commanded_mode = BatteryMode.MANUAL
        return captured, scheduled, clock, states

    @staticmethod
    def _pick(state_machine, mode):
        """The select's path: command the mode, then the next tick parks MANUAL."""
        state_machine.set_commanded_mode(mode)
        assert state_machine._handle_automation_disabled() is True
        assert state_machine._commanded_mode == BatteryMode.MANUAL

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", NON_CHARGE)
    async def test_non_charge_pick_is_corrected(
        self, armed, state_machine, mock_hass, mode
    ):
        captured, _, _, _ = armed
        self._pick(state_machine, mode)

        await self._flip(captured)

        mock_hass.services.async_call.assert_called_once_with(
            "switch", "turn_off", {"entity_id": self._ENTITY}, blocking=True
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", CHARGING)
    async def test_charging_pick_is_left_alone(
        self, armed, state_machine, mock_hass, mode
    ):
        captured, _, _, _ = armed
        self._pick(state_machine, mode)

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("persisted", "corrected"),
        [
            ("self_consumption", True),
            ("spike_discharge", True),
            ("proactive_export", True),
            (None, True),
            ("grid_charging", False),
            ("boost_charging", False),
            ("automatic", False),
            ("nonsense", False),
        ],
    )
    async def test_no_pick_this_session_uses_the_persisted_pick(
        self, armed, state_machine, mock_hass, persisted, corrected
    ):
        """After a restart nothing was picked in memory; the persisted pick rules."""
        captured, _, _, _ = armed
        options = {} if persisted is None else {"manual_battery_mode": persisted}
        state_machine._get_option = lambda key, default=None: options.get(key, default)
        assert state_machine._handle_automation_disabled() is True

        await self._flip(captured)

        assert (mock_hass.services.async_call.await_count == 1) is corrected

    @pytest.mark.asyncio
    async def test_session_pick_wins_over_stale_persisted_pick(
        self, armed, state_machine, mock_hass
    ):
        captured, _, _, _ = armed
        state_machine._get_option = lambda key, default=None: {
            "manual_battery_mode": "grid_charging"
        }.get(key, default)
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)

        mock_hass.services.async_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_automation_back_on_forgets_the_pick(
        self, armed, state_machine, mock_hass
    ):
        """A charging pick must not outlive automation and misread a later switch-off."""
        captured, _, _, states = armed
        self._pick(state_machine, BatteryMode.GRID_CHARGING)
        states["automation_enabled"] = True
        assert state_machine._handle_automation_disabled() is False
        states["automation_enabled"] = False
        state_machine._commanded_mode = BatteryMode.MANUAL

        await self._flip(captured)

        mock_hass.services.async_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self, armed, state_machine, mock_hass):
        captured, scheduled, _, states = armed
        states["dry_run"] = True
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()
        assert scheduled == []

    @pytest.mark.asyncio
    async def test_tesla_override_is_left_alone(self, armed, state_machine, mock_hass):
        captured, _, _, _ = armed
        state_machine._tesla_override_detected = True
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_write_in_flight_is_left_alone(self, armed, state_machine, mock_hass):
        captured, _, _, _ = armed
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)
        state_machine._in_mode_transition = True

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_guard_and_backoff_apply_in_manual(
        self, armed, state_machine, mock_hass
    ):
        """Same cooldown as automation: a bounce inside the guard is re-checked once."""
        captured, scheduled, clock, _ = armed
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)
        clock["now"] += timedelta(seconds=10)
        await self._flip(captured)

        assert mock_hass.services.async_call.await_count == 1
        assert [s["delay"] for s in scheduled] == [50]

        scheduled[0]["action"](None)  # guard expired, switch still on
        clock["now"] += timedelta(seconds=50)
        for _ in range(3):
            await asyncio.sleep(0)
        assert mock_hass.services.async_call.await_count == 2
        assert state_machine._listener_guard_seconds == 120

    @pytest.mark.asyncio
    async def test_alert_arms_but_a_held_correction_cancels_it(
        self, armed, state_machine, mock_hass
    ):
        """The #1211 timer still arms in MANUAL; the correction's off event ends it."""
        captured, _, _, _ = armed
        unattended = captured["unattended"]
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)
        assert [t["delay"] for t in unattended] == [
            GRID_CHARGING_UNATTENDED_ALERT_SECONDS
        ]
        captured["callback"](self._make_event("off"))

        unattended[0]["cancel"].assert_called_once()

    @pytest.mark.asyncio
    async def test_alert_still_fires_when_the_correction_does_not_hold(
        self, armed, state_machine, mock_notification_service
    ):
        captured, _, _, _ = armed
        alerts = AsyncMock()
        mock_notification_service.send_grid_charging_unattended_notification = alerts
        self._pick(state_machine, BatteryMode.SELF_CONSUMPTION)

        await self._flip(captured)  # corrected, but never reports back off
        captured["unattended"][-1]["action"](None)
        for _ in range(3):
            await asyncio.sleep(0)

        alerts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_saved_charging_pick_survives_a_restart_in_grace(
        self, armed, state_machine, mock_hass
    ):
        """After a restart the commanded mode is still self consumption during
        startup grace; automation saved off with a saved charging pick must
        not let the listener switch that pick's grid charging off."""
        captured, _, _, _ = armed
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._get_option = lambda key, default=None: {
            "manual_battery_mode": "grid_charging"
        }.get(key, default)

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()

    @pytest.mark.asyncio
    async def test_saved_non_charge_pick_is_defended_during_grace(
        self, armed, state_machine, mock_hass
    ):
        captured, _, _, _ = armed
        state_machine._commanded_mode = BatteryMode.SELF_CONSUMPTION
        state_machine._get_option = lambda key, default=None: {
            "manual_battery_mode": "spike_discharge"
        }.get(key, default)

        await self._flip(captured)

        mock_hass.services.async_call.assert_called_once()

    @pytest.mark.asyncio
    async def test_automation_back_on_with_saved_charging_pick_writes_nothing(
        self, armed, state_machine, mock_hass
    ):
        """Back on, the commanded charging mode rules, not the saved pick (#1216)."""
        captured, _, _, states = armed
        states["automation_enabled"] = True
        state_machine._commanded_mode = BatteryMode.GRID_CHARGING
        state_machine._get_option = lambda key, default=None: {
            "manual_battery_mode": "grid_charging"
        }.get(key, default)

        await self._flip(captured)

        mock_hass.services.async_call.assert_not_called()
