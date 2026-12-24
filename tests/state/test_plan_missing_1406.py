"""Issue #1406: with no plan, the last mode must not be held indefinitely.

Real state machine and readiness gate; the computation engine is a stub that
leaves behind what a cycle with a plan, without one, or raising leaves.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.localshift.computation_engine import ComputationEngine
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
        self.flag = None  # the provider's demand-window flag; None = the clock

    def compute_derived_values(self, data):
        data.plan_made = False
        if self.state == "raise":
            raise RuntimeError("boom")
        ComputationEngine._detect_hardware_modes(MagicMock(), data)
        in_window = self.flag if self.flag is not None else self.rig.now.hour >= 15
        data.demand_window_active = (
            self.rig.switches["demand_window_block"] and in_window
        )
        if self.state == "none":
            return
        data.plan_made = True
        if data.mode_decision_allowed:
            data.active_mode = self.plan_mode
        if self.state == "late":
            raise RuntimeError("a step after the optimizer")


def test_computing_clears_the_last_plan_first():
    data = CoordinatorData()
    data.manual_override = True

    ComputationEngine(
        MagicMock(), MagicMock(options={}), MagicMock(), lambda key: False
    ).compute_derived_values(data)

    assert data.plan_made is False


def _new_rig(**switches):
    switches = {"demand_window_block": True, **switches}
    rig = _Rig(switches=switches)
    rig.switches = switches
    return rig


def _rig(mode, start="14:00", **switches):
    rig = _new_rig(**switches)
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

    assert PLAN_MISSING_LIMIT_MINUTES == 10
    _run(rig, 10, state)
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


@pytest.mark.parametrize("state", FAILURES)
def test_demand_window_switch_off_leaves_only_the_time_limit(state):
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30", demand_window_block=False)

    _run(rig, PLAN_MISSING_LIMIT_MINUTES, state)
    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING

    _run(rig, 1, state)
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


@pytest.mark.parametrize(
    ("commanded", "wanted", "writes"),
    [
        (BatteryMode.SELF_CONSUMPTION, BatteryMode.GRID_CHARGING, 0),
        (BatteryMode.GRID_CHARGING, BatteryMode.SELF_CONSUMPTION, 1),
    ],
    ids=["only wanted", "only running"],
)
def test_the_window_rule_covers_a_running_and_a_wanted_charge(
    commanded, wanted, writes
):
    rig = _rig(BatteryMode.SELF_CONSUMPTION, "15:30")
    rig.machine._commanded_mode = commanded
    rig.data.active_mode = wanted

    _run(rig, 1, "none")

    assert rig.writes == writes
    rig.controller.set_force_charge.assert_not_awaited()


def test_an_outage_that_is_not_the_plan_raises_no_alert(caplog):
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")
    rig.machine.entity_validator.should_allow_control_writes.return_value = False
    rig.lose_prices()

    _run(rig, 5)

    rig.notifications.send_transition_failed_notification.assert_not_awaited()


def test_no_plan_falls_back_while_only_the_forecast_is_missing(caplog):
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    rig.lose_forecast()

    _run(rig, 11, "none")

    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION
    assert "No optimizer plan since" in caplog.text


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

    _run(rig, 1, "none")  # computes, but the outage is still open
    with caplog.at_level(logging.ERROR):
        _run(rig, 3, "raise")
    assert [r for r in caplog.records if "Computing derived" in r.getMessage()] == (
        records
    )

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


def _failing_writes(rig):
    attempts = []

    async def fail(*args, **kwargs):
        attempts.append(rig.now)
        return False

    rig.controller.set_self_consumption = AsyncMock(side_effect=fail)
    return attempts


def test_a_failing_write_in_the_window_is_retried_every_evaluation():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:00")
    attempts = _failing_writes(rig)

    _run(rig, 20, "none")

    assert len(attempts) == 20
    rig.notifications.send_transition_failed_notification.assert_awaited_once()


def test_backoff_outside_the_window_does_not_carry_into_it():
    rig = _rig(BatteryMode.GRID_CHARGING, "14:00")
    attempts = _failing_writes(rig)

    _run(rig, 59, "none")  # to 14:59
    gaps = [(b - a) // MINUTE for a, b in zip(attempts, attempts[1:], strict=False)]
    assert gaps == [5, 10, 20]
    rig.notifications.send_transition_failed_notification.assert_not_awaited()

    before = len(attempts)
    _run(rig, 5, "none")  # 15:00 .. 15:04
    assert len(attempts) == before + 5
    rig.notifications.send_transition_failed_notification.assert_awaited_once()


@pytest.mark.parametrize(("start", "writes"), [("15:00", 2), ("09:00", 0)])
def test_a_failed_stop_is_retried_while_the_recovery_is_confirmed(start, writes):
    rig = _rig(BatteryMode.GRID_CHARGING, start)
    attempts = _failing_writes(rig)
    _run(rig, 11 if start == "09:00" else 2, "none")
    before = len(attempts)

    _run(rig, 2, "ok")  # the outage closes on the third good cycle

    assert len(attempts) - before == writes


def test_no_alert_while_tesla_has_control():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")
    rig.machine._handle_tesla_override_state = AsyncMock(return_value=True)

    _run(rig, 5, "none")

    assert rig.writes == 0
    rig.notifications.send_transition_failed_notification.assert_not_awaited()


def test_each_outage_alerts_once():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30")
    veto = rig.machine.entity_validator.should_allow_control_writes
    for outage in (1, 2):
        veto.return_value = False
        rig.machine._commanded_mode = BatteryMode.GRID_CHARGING
        _run(rig, 3, "none")
        veto.return_value = True
        _run(rig, 1, "none")
        _run(rig, 3)
        assert (
            rig.notifications.send_transition_failed_notification.await_count == outage
        )


@pytest.mark.parametrize("state", ["raise", "late"])
def test_no_health_check_on_a_failed_cycle(state):
    rig = _rig(BatteryMode.SELF_CONSUMPTION, "09:00")
    rig.data.operation_mode = "self_consumption"
    rig.lose_prices()  # the gate runs the health check in this outage
    _run(rig, 8)
    rig.controller.verify_current_state.assert_awaited()
    rig.controller.verify_current_state.reset_mock()

    _run(rig, 8, state)

    rig.controller.verify_current_state.assert_not_awaited()


def test_a_cycle_that_fails_after_the_plan_still_counts_as_no_plan():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")

    _run(rig, 11, "late")

    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION


def test_the_startup_grace_is_not_counted():
    rig = _restart("09:00")
    rig.machine._startup_grace_until = rig.now + timedelta(minutes=5)

    _run(rig, 14, "none")  # nine minutes after the grace ends at 09:05
    assert rig.data.plan_missing_since is None

    _run(rig, 1, "none")
    assert rig.data.plan_missing_since is not None


@pytest.mark.parametrize("closing", ["none", "raise", "late"])
def test_a_decision_stays_owed_until_a_real_plan_has_used_it(closing):
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    _run(rig, 11, "none")
    _run(rig, 2, "ok")  # flat price from here on
    _run(rig, 1, closing)  # the cycle that closes the outage

    _run(rig, 4, "ok")

    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING


def _minutes_until_stopped(rig, minutes):
    """Evaluate a raising compute until SELF_CONSUMPTION is written."""
    for minute in range(1, minutes + 1):
        _run(rig, 1, "raise")
        if rig.controller.set_self_consumption.await_count:
            return minute
    return None


@pytest.mark.parametrize(("start", "limit"), [("14:30", 12), ("15:05", 2)])
def test_a_reload_that_raises_from_the_first_pass_is_bounded(start, limit):
    """No switch event: only the evaluations can end the charge."""
    rig = _restart(start)

    stopped = _minutes_until_stopped(rig, 90)

    assert stopped is not None and stopped <= limit


def test_a_blind_guess_is_not_verified_by_a_cycle_that_raised():
    rig = _restart("14:53")
    _run(rig, 2, "raise")
    status = dict(rig.data.automation_ready_status)
    rig.data.automation_ready = False
    rig.data.automation_ready_status = {**status, "prices_available": False}
    _run(rig, 1, "raise")
    rig.data.automation_ready = True
    rig.data.automation_ready_status = status

    assert _minutes_until_stopped(rig, 30) <= 5  # 15:01 at the latest


def test_the_first_successful_compute_reads_the_mode_again():
    """Guessed blind as self consumption, so only a re-read finds the charge."""
    rig = _restart("09:00")
    _run(rig, 2, "raise")
    assert rig.machine._commanded_mode == BatteryMode.SELF_CONSUMPTION

    _run(rig, 1, "none")

    rig.controller.set_self_consumption.assert_awaited_once()


def test_a_first_compute_with_inputs_still_missing_keeps_the_charge_unverified():
    rig = _restart("09:00")
    _run(rig, 2, "raise")
    rig.data.automation_ready = False
    rig.data.automation_ready_status = {
        "soc": False,
        "prices_available": True,
        "operation_mode": True,
        "backup_reserve": True,
    }

    _run(rig, 1)

    assert rig.machine._commanded_mode == BatteryMode.GRID_CHARGING
    assert rig.machine._readiness_hardware_unverified


@pytest.mark.parametrize("flag", [False, True])
def test_the_window_is_the_flag_computing_set(flag):
    rig = _rig(BatteryMode.GRID_CHARGING, "15:30" if not flag else "09:00")
    rig.engine.flag = flag

    _run(rig, 1, "none")

    assert rig.writes == int(flag)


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
    rig = _new_rig(**kwargs)
    hour, minute = map(int, start.split(":"))
    rig.now = T0.replace(hour=hour, minute=minute)
    rig.engine = _Planner(rig, BatteryMode.GRID_CHARGING)
    rig.data.operation_mode = "backup"
    rig.data.backup_reserve = 80  # the derived flags are left for computing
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
    assert attributes["automation_ready"] is False
    assert any("No optimizer plan since" in m for m in attributes["missing_inputs"])


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize(
    ("soc", "expected"), [(50.0, True), (None, False)], ids=["plan", "bad-soc"]
)
def test_the_facade_says_whether_the_cycle_made_a_plan(soc, expected, frozen):
    data = CoordinatorData()
    data.soc = soc
    data.plan_made = not expected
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


def _recovering(rig):
    """A failed stop in the window, then good cycles again."""
    attempts = _failing_writes(rig)
    _run(rig, 2, "none")
    return attempts


def test_the_recovery_retry_yields_to_a_tesla_override():
    rig = _rig(BatteryMode.GRID_CHARGING, "15:00")
    attempts = _recovering(rig)
    before = len(attempts)
    override = rig.machine._handle_tesla_override_state = AsyncMock(return_value=True)

    _run(rig, 1)

    assert len(attempts) == before
    assert override.await_args.kwargs["probe_mode"] == BatteryMode.SELF_CONSUMPTION


def test_no_recovery_retry_outside_the_window_once_the_backoff_has_passed():
    rig = _rig(BatteryMode.GRID_CHARGING, "09:00")
    attempts = _failing_writes(rig)
    _run(rig, 11, "none")
    rig.machine._readiness_last_attempt = None
    before = len(attempts)

    _run(rig, 1)

    assert len(attempts) == before


@pytest.mark.parametrize("path", ["finalize", "reprobe", "manual_pick", "off"])
def test_a_mode_that_is_now_known_is_not_guessed_again(path):
    switches = {"automation_enabled": path != "off"}
    rig = _rig(BatteryMode.SELF_CONSUMPTION, "09:00", **switches)
    machine = rig.machine
    machine._mode_inferred_blind = True

    if path == "finalize":
        asyncio.run(
            machine._finalize_successful_transition(
                rig.data, BatteryMode.SELF_CONSUMPTION, BatteryMode.GRID_CHARGING
            )
        )
    elif path == "reprobe":
        machine._detect_tesla_override = MagicMock(return_value=True)
        machine._tesla_override_is_corroborated = MagicMock(return_value=False)
        machine._tesla_override_detected = True
        machine._tesla_override_detected_at = rig.now - timedelta(hours=1)
        asyncio.run(
            machine._handle_tesla_override_state(
                rig.data, rig.now, probe_mode=BatteryMode.SELF_CONSUMPTION
            )
        )
    elif path == "manual_pick":
        machine.set_commanded_mode(BatteryMode.GRID_CHARGING)
    else:
        machine._handle_automation_disabled()

    assert machine._mode_inferred_blind is False


def test_the_mode_is_read_again_only_once():
    rig = _restart("09:00")
    _run(rig, 2, "raise")
    _run(rig, 1)
    rig.machine._commanded_mode = BatteryMode.PROACTIVE_EXPORT

    rig.machine._check_blind_inference(rig.data)

    assert rig.machine._commanded_mode == BatteryMode.PROACTIVE_EXPORT


def _lose_mode(rig):
    status = dict(rig.data.automation_ready_status)
    rig.data.automation_ready = False
    rig.data.automation_ready_status = {
        **status,
        "soc": True,
        "prices_available": True,
        "backup_reserve": True,
        "operation_mode": False,
    }
    return status


@pytest.mark.parametrize(("start", "limit"), [("14:30", 12), ("15:05", 2)])
def test_a_mode_unreadable_at_grace_end_then_a_raising_compute_is_bounded(start, limit):
    rig = _restart(start)
    status = _lose_mode(rig)
    _run(rig, 1)  # grace ends with a compute that works
    rig.data.automation_ready = True
    rig.data.automation_ready_status = status

    stopped = _minutes_until_stopped(rig, 90)

    assert stopped is not None and stopped <= limit


def test_a_restart_in_manual_is_quiet_and_still_owes_the_decision(caplog):
    rig = _restart("09:00")
    rig.data.manual_override = True
    rig.machine._manual_override_set_at = rig.now
    with caplog.at_level(logging.INFO):
        _run(rig, 2, "none")
        caplog.clear()
        _run(rig, 5, "none")
        _run(rig, 2, "raise")

    assert "fingerprint invalidated" not in caplog.text

    rig.data.manual_override = False
    rig.engine.plan_mode = BatteryMode.BOOST_CHARGING
    assert rig.data.active_mode != BatteryMode.BOOST_CHARGING
    _run(rig, 1)

    assert rig.data.active_mode == BatteryMode.BOOST_CHARGING
