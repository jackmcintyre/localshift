"""Issue #1279: turning automation back on after a manual mode hands control back.

Seen live: automation off, manual grid charging (backup mode, a high reserve,
grid charging on), then the automation switch back on. The battery-mode select
went to ``unknown`` and the Powerwall stayed in backup with the high reserve,
because the switch never cleared the manual override the select had set:

- the computation engine kept pinning ``active_mode`` at MANUAL, which is not
  one of the select's options, so Home Assistant showed ``unknown``;
- the state machine saw MANUAL desired and MANUAL commanded, a "stable" mode,
  and the health check that would have corrected the hardware skips while
  manual override is set.

These tests wire a real coordinator (switch-state bridge, options listener),
the real switch and select entities, a real ``StateMachine`` and a real
``BatteryController`` against a stateful fake Powerwall. Only the planner is
scripted: it wants self consumption, and goes through the real manual-override
check and the real decision-token commit, as the computation engine does.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import Context
from homeassistant.util import dt as dt_util

from custom_components.localshift import _async_options_updated
from custom_components.localshift.computation_engine import ComputationEngine
from custom_components.localshift.const import (
    SWITCH_AUTOMATION_ENABLED,
    TESLEMETRY_EXPORT_PV_ONLY,
    BatteryMode,
)
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.integration.controller import BatteryController
from custom_components.localshift.select import BatteryModeSelect
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.state.reader import StateReader
from custom_components.localshift.switch import SWITCH_STATE_PREFIX, LocalShiftSwitch
from tests.coordinator.test_platform_recompute_ownership import FakeConfigEntries
from tests.integration.test_controller import (
    BACKUP_RESERVE,
    ENTITY_IDS,
    EXPORT_MODE,
    GRID_CHARGING,
    OPERATION_MODE,
    FakePowerwall,
)

AUTOMATION_OPTION = f"{SWITCH_STATE_PREFIX}{SWITCH_AUTOMATION_ENABLED}"
START = datetime(2026, 10, 16, 1, 2, 30, tzinfo=UTC)

# What self consumption looks like on the Powerwall (reserve 10, no away).
SELF_CONSUMPTION_STATE = {
    OPERATION_MODE: "self_consumption",
    BACKUP_RESERVE: "10",
    EXPORT_MODE: TESLEMETRY_EXPORT_PV_ONLY,
    GRID_CHARGING: "off",
}


class PlannerEngine:
    """The computation engine's mode path, with the plan scripted.

    Manual override first (the engine's real early return), then the facade's
    real commit-or-hold on the decision token the state machine hands out.
    """

    def __init__(self, plan_mode: BatteryMode) -> None:
        self.plan_mode = plan_mode
        # Decision-token evaluations on which the planner commits nothing (no
        # slots, an invalid SOC, an error): the facade returns before the commit.
        self.skips = 0

    def compute_derived_values(self, data) -> None:
        if ComputationEngine._enter_manual_override(MagicMock(), data):
            return
        if self.skips and data.mode_decision_allowed:
            self.skips -= 1
            return
        OptimizerFacade._commit_or_hold_mode(
            data, self.plan_mode, data.mode_decision_allowed, "optimizer"
        )


def _notifications() -> MagicMock:
    notifications = MagicMock()
    for name in (
        "send_transition_notification",
        "send_transition_failed_notification",
        "send_health_correction_notification",
        "send_manual_override_timeout_notification",
        "send_automation_disabled_notification",
        "send_tesla_override_notification",
        "send_manual_action_notification",
    ):
        setattr(notifications, name, AsyncMock())
    return notifications


@pytest.fixture
def clock():
    """A controllable dt_util.now, so evaluations can be spread over time."""
    now = {"t": START}
    with patch.object(dt_util, "now", side_effect=lambda *_a, **_k: now["t"]):
        yield now


@pytest.fixture
def powerwall() -> FakePowerwall:
    return FakePowerwall(
        **{ENTITY_IDS["teslemetry_soc"]: "50"}, **SELF_CONSUMPTION_STATE
    )


@pytest.fixture
def entry():
    entry = MagicMock()
    entry.entry_id = "test_entry_1279"
    entry.data = {}
    entry.options = {AUTOMATION_OPTION: True}
    entry.update_listeners = []
    entry.add_update_listener = entry.update_listeners.append
    return entry


@pytest.fixture
def hass(powerwall, entry):
    hass = powerwall.hass
    hass.config_entries = FakeConfigEntries(hass)
    entry.add_update_listener(_async_options_updated)
    return hass


@pytest.fixture
def coordinator(hass, entry, powerwall):
    coord = LocalShiftCoordinator(hass, entry)
    data = coord.data
    data.soc = 50.0
    data.operation_mode = "self_consumption"
    data.backup_reserve = 10
    data.general_price = 0.20
    data.feed_in_price = 0.05
    data.price_spike = False
    data.demand_window_active = False
    data.manual_override = False
    data.automation_ready = True
    data.active_mode = BatteryMode.SELF_CONSUMPTION
    data.grid_services_active = False
    data.storm_watch_active = False
    data.soc_available = True
    data.prices_available = True
    data.forecast_ready = True

    controller = BatteryController(
        hass, ENTITY_IDS.get, get_option_func=coord.get_option
    )
    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.errors = []
    validator.warnings = []
    machine = StateMachine(
        controller,
        _notifications(),
        coord.get_switch_state,
        coord.get_option,
        validator,
    )
    machine._startup_grace_until = None

    coord._battery_controller = controller
    coord._state_machine = machine
    coord._computation_engine = PlannerEngine(BatteryMode.SELF_CONSUMPTION)
    coord._read_all_external_state = MagicMock()
    # The real readiness check, run on every evaluation as in production.
    coord._state_reader = StateReader(hass, entry, MagicMock())
    coord.reschedule_daily_summary_timer = MagicMock()
    coord._notification_service = None
    entry.runtime_data = coord
    return coord


async def _entities(coordinator, entry, hass):
    switch = LocalShiftSwitch(coordinator, entry, SWITCH_AUTOMATION_ENABLED)
    switch.hass = hass
    switch.async_write_ha_state = MagicMock()
    await switch.async_added_to_hass()

    select = BatteryModeSelect(coordinator, entry)
    select.hass = hass
    select._context = Context(user_id="user-1")  # a frontend pick (Issue #934)
    states: list[str | None] = []
    # HA's state is current_option only when it is one of the options, else
    # None (`unknown`) — record exactly what HA would have written.
    select.async_write_ha_state = MagicMock(
        side_effect=lambda: states.append(select.state)
    )
    await select.async_added_to_hass()
    return switch, select, states


def _norm(value: str) -> str:
    """'10.0' and '10' are the same reserve."""
    try:
        return str(int(float(value)))
    except ValueError:
        return value


async def _tick(coordinator, clock, seconds: float = 60) -> None:
    clock["t"] += timedelta(seconds=seconds)
    await coordinator.async_evaluate_state_machine()


@pytest.mark.usefixtures("mock_battery_sleep")
async def test_switch_on_after_manual_grid_charging_restores_planner_mode(
    hass, entry, coordinator, powerwall, clock
):
    switch, select, states = await _entities(coordinator, entry, hass)
    await _tick(coordinator, clock)
    assert {k: _norm(powerwall.states_by_id[k]) for k in SELF_CONSUMPTION_STATE} == (
        SELF_CONSUMPTION_STATE
    )

    # Automation off, then a manual grid-charging pick on the select.
    await switch.async_turn_off()
    await hass.config_entries.async_flush(entry)
    await select.async_select_option(BatteryMode.GRID_CHARGING.value)
    await hass.config_entries.async_flush(entry)
    await _tick(coordinator, clock)
    assert powerwall.states_by_id[OPERATION_MODE] == "backup"
    assert int(float(powerwall.states_by_id[BACKUP_RESERVE])) > 10
    assert powerwall.states_by_id[GRID_CHARGING] == "on"

    # Automation back on with the switch.
    powerwall.writes.clear()
    states.clear()
    await switch.async_turn_on()
    await hass.config_entries.async_flush(entry)
    for _ in range(3):  # later ticks must not undo it either
        await _tick(coordinator, clock)

    # The select never shows `unknown`, and lands on the planner's mode.
    assert None not in states, states
    assert select.state == BatteryMode.SELF_CONSUMPTION.value

    # Every setting the manual mode changed is put back, not only grid charging.
    for entity_id, value in SELF_CONSUMPTION_STATE.items():
        assert _norm(powerwall.states_by_id[entity_id]) == value, (
            entity_id,
            powerwall.writes,
        )
    written = {entity_id for _, entity_id, _ in powerwall.writes}
    assert {OPERATION_MODE, BACKUP_RESERVE, GRID_CHARGING} <= written, powerwall.writes
    assert coordinator.data.manual_override is False
    assert coordinator._state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


async def test_select_never_reports_manual_while_automation_on(coordinator, entry):
    """MANUAL lingering in active_mode (before the planner re-decides) shows as
    self consumption, never as a value outside the options."""
    coordinator.set_switch_state(SWITCH_AUTOMATION_ENABLED, True)
    coordinator.data.active_mode = BatteryMode.MANUAL
    select = BatteryModeSelect(coordinator, entry)

    assert select.current_option == BatteryMode.SELF_CONSUMPTION.value
    assert select.state == BatteryMode.SELF_CONSUMPTION.value


@pytest.mark.usefixtures("mock_battery_sleep")
async def test_switch_on_sends_nothing_while_the_site_is_unavailable(
    hass, entry, coordinator, powerwall, clock
):
    """A silent energy site reads `unavailable` (HA 2026.12). Handing control
    back must not decide on a mode or write to the Powerwall until it is back:
    the restore goes through the state machine's readiness gate like any
    other decision."""
    switch, select, _states = await _entities(coordinator, entry, hass)
    await _tick(coordinator, clock)
    await switch.async_turn_off()
    await hass.config_entries.async_flush(entry)
    await select.async_select_option(BatteryMode.GRID_CHARGING.value)
    await hass.config_entries.async_flush(entry)
    await _tick(coordinator, clock)

    coordinator.data.operation_mode = "unavailable"
    powerwall.writes.clear()
    await switch.async_turn_on()
    await hass.config_entries.async_flush(entry)

    assert powerwall.writes == []
    assert coordinator._state_machine._commanded_mode == BatteryMode.MANUAL


@pytest.mark.usefixtures("mock_battery_sleep")
async def test_switch_on_restores_the_powerwall_when_the_planner_skips(
    hass, entry, coordinator, powerwall, clock
):
    """The planner commits no decision on the hand-back evaluation, and the
    decision token is spent on it. The Powerwall must still leave the manual
    mode: nothing may leave MANUAL standing as the wanted mode."""
    switch, select, states = await _entities(coordinator, entry, hass)
    await _tick(coordinator, clock)
    await switch.async_turn_off()
    await hass.config_entries.async_flush(entry)
    await select.async_select_option(BatteryMode.GRID_CHARGING.value)
    await hass.config_entries.async_flush(entry)
    await _tick(coordinator, clock)
    assert powerwall.states_by_id[OPERATION_MODE] == "backup"

    coordinator._computation_engine.skips = 1
    await switch.async_turn_on()
    await hass.config_entries.async_flush(entry)
    for _ in range(3):
        await _tick(coordinator, clock)

    for entity_id, value in SELF_CONSUMPTION_STATE.items():
        assert _norm(powerwall.states_by_id[entity_id]) == value, (
            entity_id,
            powerwall.writes,
        )
    assert coordinator._state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
    assert None not in states, states


async def test_switch_on_when_already_on_is_a_no_op(hass, entry, coordinator):
    """Turning on an automation switch that is already on (no override set)
    starts no recompute of its own (#622): nothing is being handed back."""
    switch, _select, _states = await _entities(coordinator, entry, hass)
    coordinator.async_recompute_and_evaluate = AsyncMock()

    await switch.async_turn_on()

    assert hass.config_entries.dispatched == 0
    coordinator.async_recompute_and_evaluate.assert_not_awaited()


async def test_switch_on_recomputes_itself_when_the_option_was_already_on(
    hass, entry, coordinator
):
    """No options change means no update listener, so the switch runs the one
    recompute itself (as the select's automatic pick does, issue #1029)."""
    switch, _select, _states = await _entities(coordinator, entry, hass)
    coordinator.set_switch_state(SWITCH_AUTOMATION_ENABLED, False)
    coordinator.set_manual_override(True, reason="test")
    coordinator.async_recompute_and_evaluate = AsyncMock()

    await switch.async_turn_on()

    assert hass.config_entries.dispatched == 0
    coordinator.async_recompute_and_evaluate.assert_awaited_once()
    assert coordinator.data.manual_override is False


@pytest.mark.usefixtures("mock_battery_sleep")
async def test_override_timeout_restores_the_powerwall_when_the_planner_skips(
    hass, entry, coordinator, powerwall, clock
):
    """The 4-hour override timeout clears the flag in the state machine, not
    through set_manual_override. With automation on and the planner committing
    nothing on the next decision, the Powerwall must still leave the manual
    mode."""
    _switch, select, _states = await _entities(coordinator, entry, hass)
    await _tick(coordinator, clock)
    await select.async_select_option(BatteryMode.GRID_CHARGING.value)
    await hass.config_entries.async_flush(entry)
    await _tick(coordinator, clock)
    assert powerwall.states_by_id[OPERATION_MODE] == "backup"

    # Automation on with the override still set: a path that does not hand
    # back, so only the timeout will clear it.
    coordinator.set_switch_state(SWITCH_AUTOMATION_ENABLED, True)
    await _tick(coordinator, clock)
    assert coordinator.data.manual_override is True
    assert coordinator.data.active_mode == BatteryMode.MANUAL
    assert powerwall.states_by_id[OPERATION_MODE] == "backup"

    coordinator._computation_engine.skips = 1
    await _tick(coordinator, clock, seconds=5 * 3600)
    for _ in range(3):
        await _tick(coordinator, clock)

    assert coordinator.data.manual_override is False
    for entity_id, value in SELF_CONSUMPTION_STATE.items():
        assert _norm(powerwall.states_by_id[entity_id]) == value, (
            entity_id,
            powerwall.writes,
        )
    assert coordinator._state_machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
