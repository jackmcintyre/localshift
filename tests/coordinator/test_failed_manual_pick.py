"""A failed manual write must not leave automation silently off (#1294)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import Context

from custom_components.localshift.const import SWITCH_AUTOMATION_ENABLED, BatteryMode
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.integration.controller import BatteryController
from custom_components.localshift.select import BatteryModeSelect
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.switch import LocalShiftSwitch
from custom_components.localshift.utils.validation import IntegrationStatus


@pytest.fixture
def mock_hass_with_services():
    """As tests/coordinator/conftest.py."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states = MagicMock()
    hass.async_create_task = MagicMock(
        side_effect=lambda coro, name=None: (
            coro.close() if hasattr(coro, "close") else None
        )
    )
    return hass


@pytest.fixture
def coordinator(mock_hass_with_services, mock_entry):
    return LocalShiftCoordinator(mock_hass_with_services, mock_entry)


class _Powerwall:
    """Stands in for PowerwallServiceClient + TransitionValidator."""

    def __init__(self) -> None:
        self.hw = {
            "operation_mode": "self_consumption",
            "backup_reserve": 10,
            "export_mode": "pv_only",
            "grid_charging_allowed": False,
        }
        self.writes: list[tuple[str, object]] = []
        self.fail_writes = False
        self.fail_keys: set[str] = set()
        self.gate: asyncio.Event | None = None
        self.hold_reserve_100: asyncio.Event | None = None

    async def _write(self, key: str, value: object) -> bool:
        await asyncio.sleep(0)
        # Decided when the call starts, so a later change does not reach back.
        fail = self.fail_writes or key in self.fail_keys
        gate, self.gate = self.gate, None  # only the first write waits
        if gate is not None:
            await gate.wait()
        if fail:
            return False
        self.hw[key] = value
        self.writes.append((key, value))
        return True

    async def set_grid_charging_allowed(self, allowed: bool) -> bool:
        return await self._write("grid_charging_allowed", allowed)

    async def set_export_mode(self, mode: str) -> bool:
        return await self._write("export_mode", mode)

    async def set_operation_mode(self, mode: str) -> bool:
        return await self._write("operation_mode", mode)

    async def set_backup_reserve(self, reserve: float) -> bool:
        if reserve >= 80 and self.hold_reserve_100 is not None:
            await self.hold_reserve_100.wait()  # mid-recipe: a slow Teslemetry call
        return await self._write("backup_reserve", reserve)

    # TransitionValidator surface
    def get_hardware_state_snapshot(self) -> dict:
        return dict(self.hw)

    async def validate_transition(
        self,
        *,
        expected_operation_mode,
        expected_backup_reserve,
        expected_export_mode,
        expected_grid_charging_allowed=None,
        **_kwargs,
    ) -> bool:
        await asyncio.sleep(0)
        ok = (
            self.hw["operation_mode"] == expected_operation_mode
            and self.hw["backup_reserve"] == expected_backup_reserve
            and self.hw["export_mode"] == expected_export_mode
        )
        if expected_grid_charging_allowed is not None:
            ok = (
                ok
                and self.hw["grid_charging_allowed"] == expected_grid_charging_allowed
            )
        return ok


class _Engine:
    def __init__(self, plan_mode: BatteryMode) -> None:
        self.plan_mode = plan_mode

    def compute_derived_values(self, data) -> None:
        if data.manual_override:
            data.active_mode = BatteryMode.MANUAL
        elif data.mode_decision_allowed:
            data.active_mode = self.plan_mode


def _rig(plan_mode: BatteryMode):
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    entry = MagicMock()
    entry.entry_id = "review"
    entry.data = {}
    entry.options = {"battery_target": 100}

    def _update_entry(_entry, *, options=None, data=None):
        changed = options is not None and options != entry.options
        if options is not None:
            entry.options = options
        return changed

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)

    coordinator = LocalShiftCoordinator(hass, entry)
    powerwall = _Powerwall()
    controller = BatteryController(
        hass, coordinator.get_entity_id, coordinator.get_option
    )
    controller._service_client = powerwall
    controller._validator = powerwall
    controller.read_fresh_soc = MagicMock(return_value=None)
    notifications = MagicMock()
    for n in (
        "send_transition_notification",
        "send_transition_failed_notification",
        "send_health_correction_notification",
        "send_manual_override_timeout_notification",
        "send_automation_disabled_notification",
        "send_tesla_override_notification",
        "send_manual_action_notification",
        "send_grid_charging_unattended_notification",
    ):
        setattr(notifications, n, AsyncMock())
    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    machine = StateMachine(
        controller,
        notifications,
        coordinator.get_switch_state,
        coordinator.get_option,
        validator,
    )
    machine._startup_grace_until = None
    coordinator._battery_controller = controller
    coordinator._state_machine = machine
    coordinator._notification_service = notifications
    coordinator._computation_engine = _Engine(plan_mode)

    data = coordinator.data
    data.soc = 50.0
    data.operation_mode = "self_consumption"
    data.backup_reserve = 10
    data.general_price = 0.20
    data.feed_in_price = 0.05
    data.forecast_ready = True
    data.forecast_status = "ready"
    data.prices_available = True
    data.automation_ready = True
    data.automation_ready_status = {
        "soc": True,
        "prices_available": True,
        "operation_mode": True,
        "backup_reserve": True,
        "forecast": True,
    }

    select = BatteryModeSelect(coordinator, entry)
    select.hass = hass
    select.async_write_ha_state = MagicMock()
    # A dropdown pick in the frontend carries the user's id (select.py:111-143).
    select._context = Context(user_id="operator")
    switch = LocalShiftSwitch(coordinator, entry, SWITCH_AUTOMATION_ENABLED)
    switch.hass = hass
    switch.async_write_ha_state = MagicMock()
    return coordinator, machine, powerwall, select, switch, notifications


def _sync_data_from_hardware(coordinator, powerwall) -> None:
    """What the reader does on each evaluation."""
    coordinator.data.operation_mode = powerwall.hw["operation_mode"]
    coordinator.data.backup_reserve = powerwall.hw["backup_reserve"]


async def _automated_grid_charge():
    rig = _rig(BatteryMode.GRID_CHARGING)
    coordinator, machine, powerwall, *_ = rig
    await coordinator._evaluate_state_machine()
    assert machine._commanded_mode == BatteryMode.GRID_CHARGING
    assert powerwall.hw["operation_mode"] == "backup"
    return rig


def _options(coordinator):
    return coordinator.entry.options


async def test_failed_manual_pick_hands_control_back_and_tells_the_operator() -> None:
    (
        coordinator,
        machine,
        powerwall,
        select,
        _switch,
        notifications,
    ) = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
        "manual_battery_mode": "self_consumption",
    }

    powerwall.fail_writes = True
    await select.async_select_option("self_consumption")
    powerwall.fail_writes = False

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is True
    assert coordinator.data.manual_override is False
    assert _options(coordinator)["switch_state_automation_enabled"] is True
    assert _options(coordinator)["manual_battery_mode"] == "self_consumption"
    notifications.send_transition_failed_notification.assert_awaited_once()
    assert notifications.send_manual_action_notification.await_count == 0
    # Automation is evaluating again, so the battery is its business once more.
    _sync_data_from_hardware(coordinator, powerwall)
    await coordinator._evaluate_state_machine()
    assert machine._commanded_mode != BatteryMode.MANUAL


async def test_failed_pick_restores_the_previous_saved_manual_mode() -> None:
    (
        coordinator,
        _m,
        powerwall,
        select,
        _switch,
        notifications,
    ) = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
        "manual_battery_mode": "hold",
    }
    powerwall.fail_writes = True
    await select.async_select_option("self_consumption")
    assert _options(coordinator)["manual_battery_mode"] == "hold"


async def test_failed_pick_while_already_manual_keeps_automation_off_and_notifies() -> (
    None
):
    coordinator, _m, powerwall, select, _switch, notifications = _rig(
        BatteryMode.SELF_CONSUMPTION
    )
    coordinator.set_switch_state(SWITCH_AUTOMATION_ENABLED, False)
    coordinator.set_manual_override(True, reason="test")
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": False,
        "manual_battery_mode": "self_consumption",
    }

    powerwall.fail_writes = True
    await select.async_select_option("grid_charging")

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert coordinator.data.manual_override is True
    assert _options(coordinator)["manual_battery_mode"] == "self_consumption"
    notifications.send_transition_failed_notification.assert_awaited_once()


async def test_successful_pick_is_unchanged() -> None:
    (
        coordinator,
        _m,
        powerwall,
        select,
        _switch,
        notifications,
    ) = await _automated_grid_charge()

    await select.async_select_option("self_consumption")

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert coordinator.data.manual_override is True
    assert _options(coordinator)["manual_battery_mode"] == "self_consumption"
    assert powerwall.hw["operation_mode"] == "self_consumption"
    assert notifications.send_transition_failed_notification.await_count == 0
    notifications.send_manual_action_notification.assert_awaited_once()


async def test_failed_automation_off_write_keeps_automation_and_is_not_reported_done() -> (
    None
):
    (
        coordinator,
        _m,
        powerwall,
        _select,
        switch,
        notifications,
    ) = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
    }

    powerwall.fail_writes = True
    await switch.async_turn_off()

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is True
    assert _options(coordinator)["switch_state_automation_enabled"] is True
    notifications.send_transition_failed_notification.assert_awaited_once()
    assert notifications.send_automation_disabled_notification.await_count == 0


async def test_successful_automation_off_is_unchanged() -> None:
    (
        coordinator,
        _m,
        powerwall,
        _select,
        switch,
        notifications,
    ) = await _automated_grid_charge()

    await switch.async_turn_off()

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert powerwall.hw["operation_mode"] == "self_consumption"
    notifications.send_automation_disabled_notification.assert_awaited_once()
    assert notifications.send_transition_failed_notification.await_count == 0


async def test_self_consumption_without_a_controller_does_not_block_the_switch() -> (
    None
):
    coordinator, *_ = _rig(BatteryMode.SELF_CONSUMPTION)
    coordinator._battery_controller = None

    # Nothing is running before setup finishes, so there is nothing to fail and
    # the switch must still be able to turn automation off.
    assert await coordinator.async_set_self_consumption() is True


async def _pending(task):
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()


async def test_automatic_picked_mid_write_survives_the_failed_pick() -> None:
    coordinator, _m, powerwall, select, _switch, notifications = _rig(
        BatteryMode.SELF_CONSUMPTION
    )
    coordinator.set_switch_state(SWITCH_AUTOMATION_ENABLED, False)
    coordinator.set_manual_override(True, reason="test")
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": False,
        "manual_battery_mode": "self_consumption",
    }
    powerwall.fail_writes = True
    gate = powerwall.gate = asyncio.Event()
    pick = asyncio.create_task(select.async_select_option("grid_charging"))
    await _pending(pick)

    powerwall.fail_writes = False
    await select.async_select_option("automatic")
    gate.set()
    await pick

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is True
    assert _options(coordinator)["switch_state_automation_enabled"] is True
    assert coordinator.data.manual_override is False


async def test_a_later_pick_is_not_undone_by_an_earlier_failed_one() -> None:
    coordinator, _m, powerwall, select, _switch, _n = await _automated_grid_charge()
    gate = asyncio.Event()
    powerwall.fail_writes = True
    powerwall.gate = gate
    first = asyncio.create_task(select.async_select_option("self_consumption"))
    await _pending(first)

    powerwall.fail_writes = False
    # Manual writes are serialised (#1295): the later pick queues behind the
    # earlier one's write and runs once it has failed.
    second = asyncio.create_task(select.async_select_option("grid_charging"))
    await _pending(second)
    gate.set()
    await first
    await second

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert coordinator.data.manual_override is True
    assert _options(coordinator)["manual_battery_mode"] == "grid_charging"


async def test_partial_write_is_a_failed_pick_too() -> None:
    (
        coordinator,
        _m,
        powerwall,
        select,
        _switch,
        notifications,
    ) = await _automated_grid_charge()
    powerwall.fail_keys = {"backup_reserve"}  # the mode lands, the reserve does not

    await select.async_select_option("self_consumption")

    assert powerwall.hw["operation_mode"] == "self_consumption"
    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is True
    assert coordinator.data.manual_override is False
    notifications.send_transition_failed_notification.assert_awaited_once()


async def test_option_edited_mid_write_is_not_reverted_by_a_failed_automation_off() -> (
    None
):
    coordinator, _m, powerwall, _select, switch, _n = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
        "battery_target": 100,
    }
    gate = asyncio.Event()
    powerwall.fail_writes = True
    powerwall.gate = gate
    off = asyncio.create_task(switch.async_turn_off())
    await _pending(off)

    coordinator.entry.options = {**coordinator.entry.options, "battery_target": 80}
    gate.set()
    await off

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is True
    assert _options(coordinator)["battery_target"] == 80
    assert _options(coordinator)["switch_state_automation_enabled"] is True


async def test_failed_first_off_does_not_undo_a_later_off() -> None:
    (
        coordinator,
        _m,
        powerwall,
        _select,
        switch,
        notifications,
    ) = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
    }
    gate = asyncio.Event()
    powerwall.fail_writes = True
    powerwall.gate = gate
    first = asyncio.create_task(switch.async_turn_off())
    await _pending(first)

    powerwall.fail_writes = False
    # Serialised (#1295): the later actions queue behind the first write.
    await switch.async_turn_on()
    later = asyncio.create_task(switch.async_turn_off())
    await _pending(later)
    gate.set()
    await first
    await later

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert _options(coordinator)["switch_state_automation_enabled"] is False
    notifications.send_automation_disabled_notification.assert_awaited_once()
    assert notifications.send_transition_failed_notification.await_count == 0


async def test_a_pick_landing_during_a_failing_off_is_not_undone() -> None:
    (
        coordinator,
        _m,
        powerwall,
        select,
        switch,
        notifications,
    ) = await _automated_grid_charge()
    coordinator.entry.options = {
        **coordinator.entry.options,
        "switch_state_automation_enabled": True,
    }
    gate = asyncio.Event()
    powerwall.fail_writes = True
    powerwall.gate = gate
    off = asyncio.create_task(switch.async_turn_off())
    await _pending(off)

    # The operator picks self consumption; it lands (its writes succeed).
    powerwall.fail_writes = False
    pick = asyncio.create_task(select.async_select_option("self_consumption"))
    await _pending(pick)
    gate.set()
    await off
    await pick

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert coordinator.data.manual_override is True
    assert _options(coordinator)["manual_battery_mode"] == "self_consumption"
    assert _options(coordinator)["switch_state_automation_enabled"] is False
