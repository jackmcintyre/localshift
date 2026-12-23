"""Wrong decisions after a restart or during a mode transition.

#1305: the decision token and backstop permission stayed open across the
transition awaits. #1306: the evaluation that ended the startup grace acted on a
decision made inside it. #1307: an inferred grid charge had no expected reserve.
#1318: the grid-charging listener defended the constructor's mode.

These drive the real ``StateMachine.evaluate_state_machine``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import (
    READINESS_LOSS_CONFIRM_SECONDS,
    BatteryMode,
)
from custom_components.localshift.coordinator import CoordinatorData
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.engine.types import OptimizerConfig
from custom_components.localshift.integration.controller import BatteryController
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.utils.validation import IntegrationStatus

SELF = BatteryMode.SELF_CONSUMPTION
GRID = BatteryMode.GRID_CHARGING

# A 5-minute price boundary, so offsets place an evaluation in or out of the
# charge-start gap (#1159).
T0 = datetime(2026, 12, 12, 3, 0, 0, tzinfo=UTC)
NOW_PATH = "custom_components.localshift.state.machine.dt_util.now"
_FACADE = "custom_components.localshift.engine.optimizer_facade"


class Engine:
    """Plan scripted; commits only when the decision token allows it."""

    def __init__(self, plan_mode: BatteryMode) -> None:
        self.plan_mode = plan_mode
        self.allowed: list[bool] = []

    def compute_derived_values(self, data: CoordinatorData) -> None:
        self.allowed.append(data.mode_decision_allowed)
        if data.mode_decision_allowed:
            data.active_mode = self.plan_mode


class FacadeEngine(Engine):
    """The real facade commit path, for the charge-start gate (#1159)."""

    def __init__(self, plan_mode: BatteryMode) -> None:
        super().__init__(plan_mode)
        self.facade = OptimizerFacade()

    def compute_derived_values(self, data: CoordinatorData) -> None:
        self.allowed.append(data.mode_decision_allowed)
        with (
            patch(f"{_FACADE}.OptimizerSafetyGate") as gate,
            patch(
                f"{_FACADE}._current_slot_debug_info",
                return_value=(0, True, "", "", 0.0),
            ),
            patch(
                f"{_FACADE}._derive_runtime_apply_plan",
                return_value={"battery_mode": self.plan_mode.value, "action": "x"},
            ),
            patch.object(
                OptimizerFacade, "_precharge_backstop_mode", return_value=None
            ),
            patch.object(OptimizerFacade, "_runway_backstop_mode", return_value=None),
        ):
            gate.return_value.check_admission.return_value = SimpleNamespace(
                allowed=True, block_reason=None
            )
            self.facade._assign_active_mode(
                data, SimpleNamespace(), OptimizerConfig(), {}
            )


def _machine(
    switches: dict[str, bool] | None = None, options: dict | None = None
) -> tuple[StateMachine, MagicMock]:
    controller = MagicMock()
    for name in (
        "set_self_consumption",
        "set_force_charge",
        "set_boost_charge",
        "set_force_discharge",
        "set_proactive_export",
        "verify_current_state",
    ):
        setattr(controller, name, AsyncMock(return_value=True))
    controller.read_fresh_soc = MagicMock(return_value=None)
    notifications = MagicMock()
    for name in (
        "send_transition_notification",
        "send_transition_failed_notification",
        "send_health_correction_notification",
        "send_manual_override_timeout_notification",
    ):
        setattr(notifications, name, AsyncMock())
    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    states = {"automation_enabled": True, "dry_run": False, **(switches or {})}
    settings = options or {}
    machine = StateMachine(
        controller,
        notifications,
        lambda key: states.get(key, False),
        lambda key, default=None: settings.get(key, default),
        validator,
    )
    return machine, controller


def _data() -> CoordinatorData:
    data = CoordinatorData()
    data.soc = 50.0
    data.operation_mode = "self_consumption"
    data.backup_reserve = 10
    data.general_price = 0.20
    data.feed_in_price = 0.05
    data.decision_log = []
    data.automation_ready = True
    data.automation_ready_status = dict.fromkeys(
        ("soc", "prices_available", "operation_mode", "backup_reserve"), True
    )
    data.price_estimate = False
    return data


def _charging_data(reserve: int = 80) -> CoordinatorData:
    """Restart mid grid charge: the hardware is in backup."""
    data = _data()
    data.operation_mode = "backup"
    data.backup_reserve = reserve
    data.force_charge_active = True
    return data


def _evaluate(machine, data, engine, offset_s: float) -> None:
    with patch(NOW_PATH, return_value=T0 + timedelta(seconds=offset_s)):
        asyncio.run(machine.evaluate_state_machine(data, engine))


def _start_grace(machine, offset_s: float = 0) -> None:
    with patch(NOW_PATH, return_value=T0 + timedelta(seconds=offset_s)):
        machine.set_startup_grace(30)


# ---------------------------------------------------------------------------
# #1305
# ---------------------------------------------------------------------------


def test_token_and_backstop_are_shut_during_the_transition_awaits():
    machine, controller = _machine()
    data = _data()
    engine = Engine(GRID)
    seen = {}

    async def slow_force_charge(*_args, **_kwargs):
        # What a load-deviation or solar-event reoptimize does from a fast tick
        # while the transition holds the lock: compute out of lock.
        await asyncio.sleep(0)
        seen["decision"] = data.mode_decision_allowed
        seen["backstop"] = data.mode_backstop_allowed
        engine.plan_mode = SELF
        engine.compute_derived_values(data)
        return True

    controller.set_force_charge = AsyncMock(side_effect=slow_force_charge)

    _evaluate(machine, data, engine, 100)
    engine.plan_mode = GRID
    _evaluate(machine, data, engine, 160)

    assert seen == {"decision": False, "backstop": False}
    assert machine._commanded_mode == GRID
    controller.set_self_consumption.assert_not_awaited()


# ---------------------------------------------------------------------------
# #1306
# ---------------------------------------------------------------------------


def test_first_post_grace_evaluation_redecides_before_commanding():
    machine, controller = _machine()
    data = _charging_data()
    _start_grace(machine)
    # Inside the grace the safety gate blocks and the SC fallback is committed.
    engine = Engine(SELF)
    _evaluate(machine, data, engine, 5)

    engine.plan_mode = GRID
    _evaluate(machine, data, engine, 90)

    controller.set_self_consumption.assert_not_awaited()
    assert machine._commanded_mode == GRID

    # One grant for the grace end, not one per evaluation around it.
    _evaluate(machine, data, engine, 120)
    assert engine.allowed == [True, True, False]


def test_grace_expiring_while_the_plan_computes_is_left_to_the_next_evaluation():
    """The handler judges the grace at the same instant as the token."""
    machine, controller = _machine()
    data = _charging_data()
    _start_grace(machine)
    engine = Engine(SELF)
    _evaluate(machine, data, engine, 5)
    clock = [T0 + timedelta(seconds=29)]

    class SlowEngine(Engine):
        def compute_derived_values(self, data: CoordinatorData) -> None:
            super().compute_derived_values(data)
            clock[0] = T0 + timedelta(seconds=31)

    slow = SlowEngine(GRID)
    with patch(NOW_PATH, side_effect=lambda: clock[0]):
        asyncio.run(machine.evaluate_state_machine(data, slow))

    controller.set_self_consumption.assert_not_awaited()
    assert machine.startup_grace_until is not None

    _evaluate(machine, data, slow, 90)
    assert slow.allowed[-1] is True
    assert machine._commanded_mode == GRID
    controller.set_self_consumption.assert_not_awaited()


@pytest.mark.parametrize("second_offset", [280, 340], ids=["in gap", "after it"])
def test_charge_start_gate_at_grace_end_keeps_the_running_charge(second_offset):
    """The first post-grace evaluation lands in the price-boundary gap (#1159)."""
    machine, controller = _machine()
    data = _charging_data()
    _start_grace(machine, 200)
    engine = FacadeEngine(SELF)
    _evaluate(machine, data, engine, 205)

    engine.plan_mode = GRID
    _evaluate(machine, data, engine, 280)  # last 30 s of the interval
    controller.set_self_consumption.assert_not_awaited()
    assert machine._commanded_mode == GRID

    _evaluate(machine, data, engine, second_offset)
    controller.set_self_consumption.assert_not_awaited()
    # The grant handed back is not lost: the next evaluation decides.
    assert engine.allowed[-1] is True
    assert data.active_mode == GRID


def test_charge_start_gate_at_grace_end_still_defers_a_real_start():
    machine, controller = _machine()
    data = _data()
    _start_grace(machine, 200)
    engine = FacadeEngine(SELF)
    _evaluate(machine, data, engine, 205)

    engine.plan_mode = GRID
    _evaluate(machine, data, engine, 280)
    controller.set_force_charge.assert_not_awaited()

    _evaluate(machine, data, engine, 340)
    controller.set_force_charge.assert_awaited_once()


def test_not_ready_at_grace_end_keeps_a_token_for_the_restored_inputs():
    """Restored inside the confirm window: nothing else invalidates (#1228)."""
    machine, _ = _machine()
    data = _data()
    data.automation_ready = False
    data.automation_ready_status["soc"] = False
    _start_grace(machine)
    engine = Engine(SELF)
    _evaluate(machine, data, engine, 5)
    _evaluate(machine, data, engine, 60)

    data.automation_ready = True
    data.automation_ready_status["soc"] = True
    engine.plan_mode = GRID
    _evaluate(machine, data, engine, 90)

    assert engine.allowed[-1] is True
    assert machine._commanded_mode == GRID


def _restart_mid_charge_not_ready():
    """Grace ends inside the price-boundary gap with the reserve not ready."""
    machine, controller = _machine()
    data = _charging_data()

    async def verify(**kwargs):
        return kwargs["expected_operation_mode"] == data.operation_mode

    controller.verify_current_state = AsyncMock(side_effect=verify)
    data.automation_ready = False
    data.automation_ready_status["backup_reserve"] = False
    _start_grace(machine, 200)
    engine = FacadeEngine(SELF)
    _evaluate(machine, data, engine, 205)
    _evaluate(machine, data, engine, 275)
    engine.plan_mode = GRID
    return machine, controller, data, engine


def _become_ready(data) -> None:
    data.automation_ready = True
    data.automation_ready_status["backup_reserve"] = True


@pytest.mark.parametrize("gated_evaluations", [0, 1])
def test_not_ready_at_grace_end_leaves_a_running_charge_alone(gated_evaluations):
    machine, controller, data, engine = _restart_mid_charge_not_ready()
    if gated_evaluations:
        engine.plan_mode = SELF
        data.general_price = 0.21  # a token spent on inputs that are not ready
        _evaluate(machine, data, engine, 278)
        engine.plan_mode = GRID

    _become_ready(data)
    _evaluate(machine, data, engine, 285)  # still in the gap
    _evaluate(machine, data, engine, 345)

    controller.set_self_consumption.assert_not_awaited()
    assert machine._commanded_mode == GRID
    assert data.active_mode == GRID


def test_first_ready_evaluation_can_still_stop_the_charge():
    machine, controller, data, engine = _restart_mid_charge_not_ready()
    engine.plan_mode = SELF

    _become_ready(data)
    _evaluate(machine, data, engine, 285)

    controller.set_self_consumption.assert_awaited_once()


def test_never_ready_running_charge_ends_in_the_readiness_fallback():
    machine, controller, data, engine = _restart_mid_charge_not_ready()
    controller.set_self_consumption.assert_not_awaited()

    _evaluate(machine, data, engine, 276 + READINESS_LOSS_CONFIRM_SECONDS)

    controller.set_self_consumption.assert_awaited_once()
    assert machine._commanded_mode == SELF


# ---------------------------------------------------------------------------
# #1307
# ---------------------------------------------------------------------------


def _restart_mid_charge(target: int, hardware_reserve: int):
    machine, controller = _machine(options={"battery_target": target})

    async def verify(**kwargs):
        return abs(hardware_reserve - kwargs["expected_backup_reserve"]) < 1

    controller.verify_current_state = AsyncMock(side_effect=verify)
    data = _charging_data(hardware_reserve)
    data.soc = 30.0
    _start_grace(machine)
    engine = Engine(GRID)
    _evaluate(machine, data, engine, 60)
    _evaluate(machine, data, engine, 120)
    assert machine._commanded_mode == GRID
    return controller


@pytest.mark.parametrize("target", [50, 80, 81, 90, 99, 100])
def test_restart_mid_grid_charge_expects_what_the_recipe_writes(target):
    written = BatteryController._clamp_backup_reserve(float(target))

    controller = _restart_mid_charge(target, written)

    controller.set_force_charge.assert_not_awaited()


@pytest.mark.parametrize("target, wrong", [(100, 80), (90, 100), (50, 20)])
def test_restart_mid_grid_charge_still_corrects_a_wrong_reserve(target, wrong):
    controller = _restart_mid_charge(target, wrong)

    controller.set_force_charge.assert_awaited_once()


# ---------------------------------------------------------------------------
# #1318
# ---------------------------------------------------------------------------


def _listener_turn_offs(machine, offset_s: float) -> int:
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    with patch(NOW_PATH, return_value=T0 + timedelta(seconds=offset_s)):
        asyncio.run(
            machine._reactive_correct_grid_charging(hass, "switch.grid_charging")
        )
    return hass.services.async_call.await_count


def test_listener_waits_from_grace_expiry_until_the_mode_is_inferred():
    machine, _ = _machine()
    _start_grace(machine)

    assert _listener_turn_offs(machine, 10) == 0
    # Expired, but no evaluation yet: still the constructor's mode.
    assert _listener_turn_offs(machine, 45) == 0

    _evaluate(machine, _data(), Engine(SELF), 90)
    assert _listener_turn_offs(machine, 100) == 1


@pytest.mark.parametrize(
    "switches",
    [{}, {"automation_enabled": False}, {"dry_run": True}],
    ids=["automation on", "automation off", "dry run"],
)
@pytest.mark.parametrize("ready", [True, False], ids=["ready", "never ready"])
def test_first_evaluation_after_the_deadline_clears_the_grace(switches, ready):
    machine, _ = _machine(switches)
    data = _data()
    if not ready:
        data.automation_ready = False
        data.automation_ready_status = {}
    _start_grace(machine)

    _evaluate(machine, data, Engine(SELF), 31)

    assert machine.startup_grace_until is None


def test_listener_returns_after_the_confirm_window_when_never_ready():
    machine, _ = _machine()
    data = _data()
    data.automation_ready = False
    data.automation_ready_status["soc"] = False
    _start_grace(machine)
    engine = Engine(SELF)
    _evaluate(machine, data, engine, 60)

    # Nothing inferred, nothing written: a charge may still be running.
    assert _listener_turn_offs(machine, 70) == 0

    after = 61 + READINESS_LOSS_CONFIRM_SECONDS
    _evaluate(machine, data, engine, after)
    assert _listener_turn_offs(machine, after + 1) == 1


def test_saved_self_consumption_pick_is_still_defended_inside_the_grace():
    """Automation off: the saved pick rules, whatever the commanded mode says."""
    machine, _ = _machine({"automation_enabled": False})
    _start_grace(machine)

    assert _listener_turn_offs(machine, 10) == 1
