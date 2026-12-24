"""The periodic tick must treat an expired startup grace as over (#1292).

The grace is cleared only from inside an evaluation, and the tick refused to
evaluate while it was set, so after a restart nothing evaluated until a monitored
entity next changed. Real StateMachine and TickScheduler; everything else is a
stand-in.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.localshift.coordinator import CoordinatorData
from custom_components.localshift.coordinator.tick_scheduler import TickScheduler
from custom_components.localshift.pricing.provider import missing_price_log_level
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.utils.validation import IntegrationStatus

T0 = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone(timedelta(hours=11)))
NOW_PATH = "custom_components.localshift.state.machine.dt_util.now"


def _machine() -> StateMachine:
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
    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    states = {"automation_enabled": True, "dry_run": False}
    return StateMachine(
        controller,
        notifications,
        lambda key: states.get(key, False),
        lambda key, default=None: default,
        validator,
    )


def _scheduler(machine: StateMachine) -> tuple[TickScheduler, MagicMock]:
    coordinator = MagicMock()
    coordinator.state_machine = machine
    return TickScheduler(coordinator), coordinator


def _tick(scheduler: TickScheduler, method: str, now: datetime) -> None:
    with patch(NOW_PATH, return_value=now):
        getattr(scheduler, method)(now)


def test_fast_tick_evaluates_once_startup_grace_has_expired():
    machine = _machine()
    scheduler, coordinator = _scheduler(machine)
    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)

    for minute in range(1, 11):
        _tick(scheduler, "handle_fast_tick", T0 + timedelta(minutes=minute))

    assert coordinator.evaluation_dispatcher.on_fast_tick.call_count > 0


def test_fast_tick_still_skips_inside_the_grace():
    machine = _machine()
    scheduler, coordinator = _scheduler(machine)
    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)

    _tick(scheduler, "handle_fast_tick", T0 + timedelta(seconds=10))

    coordinator.evaluation_dispatcher.on_fast_tick.assert_not_called()
    coordinator.evaluation_dispatcher.maybe_trigger_on_startup_ready.assert_not_called()


def test_medium_tick_runs_once_startup_grace_has_expired():
    machine = _machine()
    scheduler, coordinator = _scheduler(machine)
    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)

    _tick(scheduler, "handle_medium_tick", T0 + timedelta(minutes=5))

    coordinator.entity_monitor.check_entity_health.assert_called_once()


def test_medium_tick_still_skips_inside_the_grace():
    machine = _machine()
    scheduler, coordinator = _scheduler(machine)
    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)

    _tick(scheduler, "handle_medium_tick", T0 + timedelta(seconds=10))

    coordinator.entity_monitor.check_entity_health.assert_not_called()


def test_dispatched_evaluation_clears_the_expired_grace():
    # The tick lets an evaluation through; it clears the deadline and is itself
    # an allowed re-decision although the price context has not moved (#622,
    # #1306).
    machine = _machine()
    scheduler, coordinator = _scheduler(machine)
    data = CoordinatorData()
    data.general_price = 0.20
    data.feed_in_price = 0.05
    data.decision_log = []
    data.automation_ready = True
    allowed: list[bool] = []
    engine = MagicMock()
    engine.compute_derived_values.side_effect = lambda d: allowed.append(
        d.mode_decision_allowed
    )

    def _evaluate_at(now: datetime) -> None:
        with patch(NOW_PATH, return_value=now):
            asyncio.run(machine.evaluate_state_machine(data, engine))

    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)
    _evaluate_at(T0 + timedelta(seconds=5))  # in the grace: takes the token
    coordinator.evaluation_dispatcher.on_fast_tick.side_effect = _evaluate_at

    _tick(scheduler, "handle_fast_tick", T0 + timedelta(minutes=1))

    assert allowed == [True, True]
    assert machine.startup_grace_until is None


def test_missing_price_logs_at_warning_once_the_grace_has_expired(coordinator):
    # LocalShiftCoordinator._is_in_startup_grace feeds missing_price_log_level.
    machine = _machine()
    coordinator._state_machine = machine
    with patch(NOW_PATH, return_value=T0):
        machine.set_startup_grace(30)
    coord_now = "custom_components.localshift.coordinator.coordinator.dt_util.now"

    with patch(coord_now, return_value=T0 + timedelta(seconds=10)):
        assert (
            missing_price_log_level(coordinator._is_in_startup_grace) == logging.DEBUG
        )

    # Expired but never cleared by an evaluation: still WARNING, not DEBUG.
    with patch(coord_now, return_value=T0 + timedelta(minutes=2)):
        assert machine.startup_grace_until is not None
        assert (
            missing_price_log_level(coordinator._is_in_startup_grace) == logging.WARNING
        )
