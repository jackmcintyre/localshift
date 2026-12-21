"""Issue #1295: manual writes are serialised with the recipe in flight."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import Context

from custom_components.localshift.const import (
    SWITCH_AUTOMATION_ENABLED,
    SWITCH_DRY_RUN,
    BatteryMode,
)
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.integration.controller import BatteryController
from custom_components.localshift.select import BatteryModeSelect
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.switch import LocalShiftSwitch
from custom_components.localshift.utils.validation import IntegrationStatus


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
        self.hold_reserve_100: asyncio.Event | None = None

    async def _write(self, key: str, value: object) -> bool:
        await asyncio.sleep(0)
        if self.fail_writes:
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
        hass,
        coordinator.get_entity_id,
        coordinator.get_option,
        get_dry_run=lambda: coordinator.get_switch_state(SWITCH_DRY_RUN),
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


@pytest.mark.parametrize("path", ["select_self_consumption", "automation_switch_off"])
async def test_manual_write_is_not_overwritten_by_the_recipe_in_flight(path) -> None:
    coordinator, machine, powerwall, select, switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()

    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):  # let the force-charge recipe reach its reserve write
        await asyncio.sleep(0)
    assert powerwall.hw["grid_charging_allowed"] is True  # step 1 has landed
    assert machine.in_mode_transition

    if path == "select_self_consumption":
        await select.async_select_option("self_consumption")
    else:
        await switch.async_turn_off()
    # The manual write landed in full.
    assert powerwall.hw["operation_mode"] == "self_consumption"
    assert powerwall.hw["grid_charging_allowed"] is False

    powerwall.hold_reserve_100.set()  # the slow Teslemetry call returns
    await automated
    for _ in range(3):
        _sync_data_from_hardware(coordinator, powerwall)
        await coordinator._evaluate_state_machine()

    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    assert (powerwall.hw["operation_mode"], powerwall.hw["backup_reserve"]) == (
        "self_consumption",
        10,
    ), f"automation is off, yet the Powerwall was left at {powerwall.hw}"


async def test_cancelled_recipe_is_not_reported_as_a_failure_or_retried() -> None:
    coordinator, machine, powerwall, select, _switch, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    await select.async_select_option("self_consumption")
    await automated  # the evaluation returns normally; only the recipe was cancelled
    assert machine.in_mode_transition is False
    assert machine._transition_task is None
    notifications.send_transition_failed_notification.assert_not_called()
    assert machine._pending_retry_mode is None
    assert ("backup_reserve", 100) not in powerwall.writes


async def test_cancelling_the_evaluation_itself_still_propagates() -> None:
    coordinator, _machine, powerwall, _select, _switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    automated.cancel()
    with pytest.raises(asyncio.CancelledError):
        await automated


async def test_stop_during_a_manual_takeover_still_cancels_the_evaluation() -> None:
    """F1: an outer cancel in the tick a manual write cancels the recipe is not swallowed."""
    coordinator, machine, powerwall, select, _switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    manual = asyncio.create_task(select.async_select_option("self_consumption"))
    await asyncio.sleep(0)
    machine.stop()
    with pytest.raises(asyncio.CancelledError):
        await automated
    await manual


async def test_cancelled_manual_waiter_leaves_nothing_behind() -> None:
    """F2: a manual write cancelled while waiting does not leave the supersede state set."""
    coordinator, machine, powerwall, select, _switch, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    manual = asyncio.create_task(select.async_select_option("self_consumption"))
    await asyncio.sleep(0)
    manual.cancel()
    await asyncio.gather(manual, return_exceptions=True)
    await automated
    assert machine._manual_waiters == 0
    assert machine.in_mode_transition is False


async def test_no_recipe_starts_while_a_manual_write_waits() -> None:
    """F2: a recipe about to start while a manual write waits is not started."""
    coordinator, machine, powerwall, _select, _switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    machine._manual_waiters = 1
    config = machine._get_mode_config(BatteryMode.GRID_CHARGING, coordinator.data)
    ok = await machine._run_dispatch(
        BatteryMode.GRID_CHARGING, coordinator.data, config, False
    )
    assert ok is False
    assert machine._recipe_superseded is True
    assert powerwall.writes == []
    machine._manual_waiters = 0


# --- Issue #1320: Dry Run means no path writes to the battery ---------------


@pytest.mark.parametrize("path", ["automation_switch_off", "select_pick"])
async def test_dry_run_writes_nothing_to_the_battery(path) -> None:
    coordinator, machine, powerwall, select, switch, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)

    if path == "automation_switch_off":
        await switch.async_turn_off()
        assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
        notifications.send_automation_disabled_notification.assert_awaited_once()
        notifications.send_transition_failed_notification.assert_not_called()
    else:
        await select.async_select_option("grid_charging")
        assert machine._commanded_mode == BatteryMode.GRID_CHARGING

    assert powerwall.writes == []
    assert powerwall.hw["operation_mode"] == "self_consumption"
    assert powerwall.hw["backup_reserve"] == 10


async def test_dry_run_turned_on_while_a_pick_waits_writes_nothing() -> None:
    """The pick reads Dry Run after the wait for the recipe in flight."""
    coordinator, _machine, powerwall, select, _switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    pick = asyncio.create_task(select.async_select_option("self_consumption"))
    await asyncio.sleep(0)
    writes_before = list(powerwall.writes)
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    powerwall.hold_reserve_100.set()
    await pick
    await automated

    assert powerwall.writes == writes_before  # nothing written after Dry Run on


# --- Issue #1374: Dry Run turned on mid-recipe stops the remaining writes ----


async def test_dry_run_turned_on_mid_recipe_writes_nothing_further() -> None:
    coordinator, machine, powerwall, _select, _switch, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    powerwall.hold_reserve_100 = asyncio.Event()
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    for _ in range(20):
        await asyncio.sleep(0)
    before = list(powerwall.writes)
    assert before  # the recipe is mid-write
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    powerwall.hold_reserve_100.set()
    await automated
    for _ in range(3):
        _sync_data_from_hardware(coordinator, powerwall)
        await coordinator._evaluate_state_machine()

    # The call already in flight when Dry Run went on completes (it cannot be
    # recalled); no step after it lands.
    assert powerwall.writes == [*before, ("backup_reserve", 100)]
    assert powerwall.hw["operation_mode"] != "backup"
    notifications.send_transition_failed_notification.assert_not_called()
    assert machine._pending_retry_mode is None


# --- Issue #1374 review round: manual paths keep the operator's intent -------


def _hold_op_mode(powerwall):
    gate = asyncio.Event()
    orig = powerwall.set_operation_mode

    async def held(mode):
        await gate.wait()
        return await orig(mode)

    powerwall.set_operation_mode = held
    return gate


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_dry_run_on_mid_write_keeps_automation_off() -> None:
    coordinator, _m, powerwall, _s, switch, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    gate = _hold_op_mode(powerwall)
    off = asyncio.create_task(switch.async_turn_off())
    await _settle()
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    gate.set()
    await off
    assert coordinator.get_switch_state(SWITCH_AUTOMATION_ENABLED) is False
    notifications.send_transition_failed_notification.assert_not_called()
    notifications.send_automation_disabled_notification.assert_awaited_once()


async def test_dry_run_on_mid_write_keeps_a_manual_pick() -> None:
    coordinator, machine, powerwall, select, _s, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    gate = _hold_op_mode(powerwall)
    pick = asyncio.create_task(select.async_select_option("self_consumption"))
    await _settle()
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    gate.set()
    await pick
    notifications.send_transition_failed_notification.assert_not_called()
    assert machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


async def test_a_real_rejection_during_the_toggle_still_notifies_and_retries() -> None:
    coordinator, machine, powerwall, _s, _sw, notifications = _rig(
        BatteryMode.GRID_CHARGING
    )
    gate = asyncio.Event()

    async def rejected(_allowed):
        await gate.wait()
        return False

    powerwall.set_grid_charging_allowed = rejected
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    await _settle()
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    gate.set()
    await automated
    assert machine._recipe_superseded is False
    notifications.send_transition_failed_notification.assert_awaited()
    assert machine._pending_retry_mode is not None


async def test_recipe_stopped_by_dry_run_is_finished_once_dry_run_is_off() -> None:
    coordinator, _m, powerwall, _s, _sw, _n = _rig(BatteryMode.GRID_CHARGING)
    powerwall.hold_reserve_100 = asyncio.Event()

    async def verify(
        *,
        expected_operation_mode,
        expected_backup_reserve,
        expected_export_mode=None,
        expected_grid_charging_allowed=None,
    ) -> bool:
        hw = powerwall.hw
        ok = (
            hw["operation_mode"] == expected_operation_mode
            and hw["backup_reserve"] == expected_backup_reserve
        )
        if expected_export_mode is not None:
            ok = ok and hw["export_mode"] == expected_export_mode
        if expected_grid_charging_allowed is not None:
            ok = ok and hw["grid_charging_allowed"] == expected_grid_charging_allowed
        return ok

    powerwall.verify_current_state = verify
    powerwall.read_bool = lambda *_a, **_k: powerwall.hw["grid_charging_allowed"]
    powerwall.read_float = lambda *_a, **_k: float(powerwall.hw["backup_reserve"])
    powerwall.read_str = lambda *_a, **_k: powerwall.hw["operation_mode"]
    automated = asyncio.create_task(coordinator._evaluate_state_machine())
    await _settle()
    coordinator.set_switch_state(SWITCH_DRY_RUN, True)
    powerwall.hold_reserve_100.set()
    await automated
    coordinator.set_switch_state(SWITCH_DRY_RUN, False)
    for _ in range(3):
        _sync_data_from_hardware(coordinator, powerwall)
        await coordinator._evaluate_state_machine()
    assert powerwall.hw["operation_mode"] == "backup"
