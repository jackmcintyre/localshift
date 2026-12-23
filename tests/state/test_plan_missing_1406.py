"""Issue #1406: with no plan, the last mode must not be held indefinitely.

Real state machine and readiness gate; the computation engine is a stub that
leaves behind what a cycle with a plan, without one, or raising leaves.
"""

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.localshift.const import (
    PLAN_MISSING_LIMIT_MINUTES,
    BatteryMode,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.sensors.status import AutomationReadySensor
from tests.engine.test_slot_schedule_degradation import _facade_with_stub_planner
from tests.state.test_readiness_fallback import T0, _Rig

MINUTE = timedelta(minutes=1)
CHARGES = [BatteryMode.GRID_CHARGING, BatteryMode.BOOST_CHARGING]
NOT_CHARGES = [BatteryMode.PROACTIVE_EXPORT, BatteryMode.SPIKE_DISCHARGE]
FAILURES = ["none", "raise"]


class _Planner:
    """Stands in for the computation engine; ``state`` is this cycle's outcome."""

    def __init__(self, rig, plan_mode):
        self.rig = rig
        self.plan_mode = plan_mode
        self.state = "ok"

    def compute_derived_values(self, data):
        data.plan_made = False
        if self.state == "raise":
            raise RuntimeError("boom")
        if self.state == "none":
            return
        data.plan_made = True
        if data.mode_decision_allowed:
            data.active_mode = self.plan_mode


def _rig(mode, start="14:00", **switches):
    rig = _Rig(switches={"demand_window_block": True, **switches})
    hour, minute = map(int, start.split(":"))
    rig.now = T0.replace(hour=hour, minute=minute)
    rig.engine = _Planner(rig, mode)
    rig.machine._commanded_mode = mode
    rig.data.active_mode = mode
    rig.tick()
    return rig


def _run(rig, minutes, state="ok"):
    rig.engine.state = state
    for _ in range(minutes):
        rig.tick(MINUTE)


def _minutes_charging_in_window(rig, minutes, state):
    count = 0
    for _ in range(minutes):
        _run(rig, 1, state)
        if rig.now.hour >= 15 and rig.machine._commanded_mode in CHARGES:
            count += 1
    return count


@pytest.mark.parametrize("state", FAILURES)
@pytest.mark.parametrize("mode", CHARGES)
@pytest.mark.parametrize("start", ["14:39", "14:54"])
def test_a_charge_without_a_plan_does_not_run_into_the_window(start, mode, state):
    rig = _rig(mode, start)

    assert _minutes_charging_in_window(rig, 90, state) <= 1
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


@pytest.mark.parametrize("state", FAILURES)
def test_a_charge_already_in_the_window_stops_on_the_first_planless_tick(state):
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")

    _run(rig, 1, state)

    rig.controller.set_self_consumption.assert_awaited_once()


@pytest.mark.parametrize("state", FAILURES)
@pytest.mark.parametrize("mode", CHARGES + NOT_CHARGES)
def test_off_the_window_a_plan_is_missed_for_ten_minutes_first(mode, state):
    rig = _rig(mode, "10:00")

    _run(rig, PLAN_MISSING_LIMIT_MINUTES, state)
    assert rig.machine._commanded_mode == mode
    rig.controller.set_self_consumption.assert_not_awaited()

    _run(rig, 1, state)
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
    rig.controller.set_self_consumption.assert_awaited_once()


@pytest.mark.parametrize("mode", NOT_CHARGES)
def test_one_missed_cycle_in_the_window_leaves_an_export_alone(mode):
    rig = _rig(mode, "16:00")

    _run(rig, 1, "none")
    _run(rig, 1)

    assert rig.machine._commanded_mode == mode
    assert rig.writes == 0


def test_demand_window_switch_off_leaves_only_the_time_limit():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30", demand_window_block=False)

    _run(rig, PLAN_MISSING_LIMIT_MINUTES, "none")
    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING

    _run(rig, 1, "none")
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


def test_a_plan_that_comes_and_goes_stops_once_and_restarts_once():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    _run(rig, PLAN_MISSING_LIMIT_MINUTES + 1, "none")
    assert rig.writes == 1

    for _ in range(15):
        _run(rig, 1, "ok")
        _run(rig, 1, "none")
    assert rig.writes == 1
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION

    rig.data.general_price = 0.01  # a fresh price context after recovery
    _run(rig, 5)
    assert rig.writes == 2
    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING


def test_alternating_from_the_start_writes_nothing():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")

    for _ in range(30):
        _run(rig, 1, "none")
        _run(rig, 1, "ok")

    assert rig.writes == 0


def test_a_recovery_that_fails_on_its_last_cycle_does_not_restart_the_charge():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    _run(rig, PLAN_MISSING_LIMIT_MINUTES + 1, "none")

    _run(rig, 2, "ok")
    _run(rig, 5, "none")

    rig.controller.set_force_charge.assert_not_awaited()


def test_a_long_frozen_healthy_period_never_counts_as_missing():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")

    _run(rig, 6 * PLAN_MISSING_LIMIT_MINUTES)

    assert rig.writes == 0
    assert rig.data.plan_missing_since is None


def test_a_raising_cycle_logs_once_per_outage_and_acts_on_nothing(caplog):
    rig = _rig(BatteryMode.SELF_CONSUMPTION, "09:00")
    rig.data.active_mode = BatteryMode.BOOST_CHARGING  # half-updated data
    rig.controller.verify_current_state.reset_mock()

    with caplog.at_level(logging.ERROR):
        _run(rig, 30, "raise")

    assert rig.writes == 0
    rig.controller.verify_current_state.assert_not_awaited()
    records = [r for r in caplog.records if "Computing derived" in r.getMessage()]
    assert len(records) == 1
    assert records[0].exc_info

    _run(rig, 3)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        _run(rig, 3, "raise")
    assert len(caplog.records) == 1


@pytest.mark.parametrize("who", ["manual_override", "automation_off"])
def test_a_saved_pick_is_left_alone_and_hand_back_gets_a_fresh_limit(who):
    switches = {"automation_enabled": who != "automation_off"}
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30", **switches)
    rig.data.manual_override = who == "manual_override"
    rig.machine._manual_override_set_at = rig.now

    _run(rig, 2 * PLAN_MISSING_LIMIT_MINUTES, "none")

    assert rig.writes == 0
    assert rig.data.plan_missing_since is None


def test_dry_run_writes_nothing():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30", dry_run=True)

    _run(rig, 5, "none")

    calls = rig.controller.set_self_consumption.await_args_list
    assert calls
    assert all(call.args[1] is True for call in calls)
    assert rig.writes == len(calls)


def test_a_vetoed_fallback_in_the_window_tells_the_user_once():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")
    veto = rig.machine.entity_validator.should_allow_control_writes
    veto.return_value = False

    _run(rig, 10, "none")

    assert rig.writes == 0
    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING
    rig.notifications.send_transition_failed_notification.assert_awaited_once()

    veto.return_value = True
    _run(rig, 1, "none")
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


def test_a_failing_write_in_the_window_retries_on_the_backoff():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:00")
    attempts = []

    async def fail(*args, **kwargs):
        attempts.append(rig.now)
        return False

    rig.controller.set_self_consumption = AsyncMock(side_effect=fail)

    _run(rig, 100, "none")

    gaps = [(b - a) // MINUTE for a, b in zip(attempts, attempts[1:], strict=False)]
    assert gaps == [5, 10, 20, 30, 30]
    rig.notifications.send_transition_failed_notification.assert_awaited_once()


def test_a_restart_with_no_plan_stops_the_charge_once():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    rig.data.operation_mode = "backup"
    rig.machine._startup_grace_until = rig.now + timedelta(seconds=30)

    _run(rig, 40, "none")

    rig.controller.set_self_consumption.assert_awaited_once()
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
    charges = rig.controller.set_force_charge.await_count

    _run(rig, 40, "none")

    assert rig.controller.set_force_charge.await_count == charges


class _Held(_Planner):
    """The price-boundary gap hands back the token every time (#1159)."""

    def compute_derived_values(self, data):
        super().compute_derived_values(data)
        data.mode_decision_unspent = True


def _restart(start, **kwargs):
    """A restart mid grid charge: hardware in backup, nothing decided yet."""
    rig = _Rig(switches={"demand_window_block": True, **kwargs})
    hour, minute = map(int, start.split(":"))
    rig.now = T0.replace(hour=hour, minute=minute)
    rig.engine = _Planner(rig, BatteryMode.GRID_CHARGING)
    rig.data.operation_mode = "backup"
    rig.data.backup_reserve = 80
    rig.data.force_charge_active = True
    rig.machine._startup_grace_until = rig.now + timedelta(seconds=30)
    return rig


@pytest.mark.parametrize(
    ("start", "late"), [("14:30", "forecast"), ("14:50", "soc")], ids=str
)
def test_a_late_input_then_a_raising_compute_is_bounded(start, late):
    rig = _restart(start)
    status = dict(rig.data.automation_ready_status)
    rig.data.automation_ready = False
    rig.data.automation_ready_status = {**status, "soc": True, late: False}
    rig.tick(MINUTE)
    rig.data.automation_ready = True
    rig.data.automation_ready_status = status

    assert _minutes_charging_in_window(rig, 90, "raise") <= 1
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


def test_a_held_first_evaluation_then_a_raising_compute_is_bounded():
    rig = _restart("14:57")
    rig.engine = _Held(rig, BatteryMode.GRID_CHARGING)
    _run(rig, 1)
    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING

    assert _minutes_charging_in_window(rig, 60, "raise") <= 1


@pytest.mark.parametrize("state", FAILURES)
@pytest.mark.parametrize("bad_minute", [0, 1, 2])
def test_one_planless_evaluation_at_window_start_does_not_pin_the_charge(
    bad_minute, state
):
    rig = _rig(BatteryMode.GRID_CHARGING, "14:58")
    _run(rig, 1 + bad_minute)
    _run(rig, 1, state)
    rig.engine.plan_mode = BatteryMode.SELF_CONSUMPTION

    assert _minutes_charging_in_window(rig, 30, "ok") <= 1
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


def test_the_price_gap_hold_does_not_skip_the_readiness_fallback():
    rig = _restart("09:00")
    rig.engine = _Held(rig, BatteryMode.GRID_CHARGING)
    _run(rig, 2)
    rig.data.automation_ready = False
    rig.data.automation_ready_status = {
        **rig.data.automation_ready_status,
        "soc": False,
    }

    _run(rig, 4)

    rig.controller.set_self_consumption.assert_awaited_once()


def test_status_says_there_is_no_plan():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")
    _run(rig, 1, "none")
    sensor = AutomationReadySensor.__new__(AutomationReadySensor)
    sensor.coordinator = type("C", (), {"data": rig.data})()

    sensor._update_from_coordinator()
    attributes = sensor.extra_state_attributes

    assert sensor._attr_native_value == "not_ready"
    assert any("No optimizer plan since" in m for m in attributes["missing_inputs"])


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize(
    ("soc", "expected"), [(50.0, True), (None, False)], ids=["plan", "bad-soc"]
)
def test_the_facade_says_whether_the_cycle_made_a_plan(soc, expected, frozen):
    data = CoordinatorData()
    data.soc = soc
    data.plan_made = False
    data.mode_decision_allowed = not frozen
    facade = _facade_with_stub_planner("forecast_current")
    facade._planner.plan.return_value.decisions = [MagicMock()]

    facade.run_inline(
        data=data,
        now_dt=datetime(2026, 2, 16, 10, 0, tzinfo=UTC),
        config_options={},
    )

    assert data.plan_made is expected


@pytest.mark.parametrize(
    "broken",
    [{"success": False}, {"decisions": []}],
    ids=["solve-failed", "no-decisions"],
)
def test_a_blocked_safety_gate_is_no_plan(broken):
    data = CoordinatorData()
    data.soc = 50.0
    data.plan_made = False
    facade = _facade_with_stub_planner("forecast_current")
    facade._planner.plan.return_value.decisions = [MagicMock()]
    for name, value in broken.items():
        setattr(facade._planner.plan.return_value, name, value)

    facade.run_inline(
        data=data,
        now_dt=datetime(2026, 2, 16, 10, 0, tzinfo=UTC),
        config_options={},
    )

    assert data.plan_made is False
