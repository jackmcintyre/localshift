"""Issue #1289: the price-outage readiness fallback is not vetoed by the outage.

The issue's own proof, run with the real EntityValidator (the rig in
test_readiness_fallback.py uses a validator that always says yes).
"""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import (
    READINESS_LOSS_CONFIRM_SECONDS,
    BatteryMode,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.utils.validation import (
    EntityValidator,
    IntegrationStatus,
)

T0 = datetime(2026, 12, 12, 14, 0, 0, tzinfo=timezone(timedelta(hours=11)))


NOW_PATH = "custom_components.localshift.state.machine.dt_util.now"


class _Engine:
    def __init__(self, plan_mode):
        self.plan_mode = plan_mode

    def compute_derived_values(self, data):
        if data.mode_decision_allowed:
            data.active_mode = self.plan_mode


def _machine(controller=None, switches=None):
    controller = controller or MagicMock()
    if isinstance(controller, MagicMock):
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
        "send_automation_disabled_notification",
        "send_tesla_override_notification",
    ):
        setattr(notifications, name, AsyncMock())
    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    states = {"automation_enabled": True, "dry_run": False}
    states.update(switches or {})
    machine = StateMachine(
        controller,
        notifications,
        lambda key: states.get(key, False),
        lambda key, default=None: default,
        validator,
    )
    return machine, controller


def _ready_data():
    data = CoordinatorData()
    data.soc = 50.0
    data.operation_mode = "self_consumption"
    data.backup_reserve = 10
    data.general_price = 0.20
    data.feed_in_price = 0.05
    data.decision_log = []
    data.forecast_consumption_source_counts = {}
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
    data.manual_override = False
    return data


_SITE_IDS = {
    "teslemetry_soc": "sensor.site_soc",
    "teslemetry_operation_mode": "select.site_operation_mode",
    "teslemetry_backup_reserve": "number.site_backup_reserve",
    "teslemetry_allow_export": "select.site_allow_export",
    "teslemetry_allow_charging_from_grid": "switch.site_allow_charging_from_grid",
    "pricing_general_price": "sensor.general_price",
    "pricing_feed_in_price": "sensor.feed_in_price",
}


def _site_hass(states):
    hass = MagicMock()
    hass.states.get = lambda eid: (
        SimpleNamespace(
            state=states[eid],
            attributes={},
            last_updated=datetime.now(UTC),
            last_reported=datetime.now(UTC),
        )
        if eid in states
        else None
    )
    return hass


@pytest.mark.parametrize(
    "health_check_before_confirm",
    [
        pytest.param(True, id="5-min-health-check-lands-inside-the-120s-window"),
        pytest.param(False, id="health-check-lands-after-the-window"),
    ],
)
def test_f8_price_outage_falls_back_to_self_consumption(health_check_before_confirm):
    states = {
        "sensor.site_soc": "50",
        "select.site_operation_mode": "backup",
        "number.site_backup_reserve": "80",
        "select.site_allow_export": "pv_only",
        "switch.site_allow_charging_from_grid": "off",
        "sensor.general_price": "0.08",
        "sensor.feed_in_price": "0.02",
    }
    validator = EntityValidator(_site_hass(states), _SITE_IDS.get)
    validator.check_all_entities()
    assert validator.should_allow_automation(log=False)

    machine, controller = _machine()
    machine._startup_grace_until = None
    machine.entity_validator = validator
    machine._commanded_mode = BatteryMode.GRID_CHARGING  # cheap overnight charge
    data = _ready_data()
    data.operation_mode = "backup"
    data.backup_reserve = 80
    data.active_mode = BatteryMode.GRID_CHARGING
    engine = _Engine(BatteryMode.GRID_CHARGING)

    def tick(now):
        with patch(NOW_PATH, return_value=now):
            asyncio.run(machine.evaluate_state_machine(data, engine))

    # The Amber feed drops: both price entities read `unavailable`.
    states["sensor.general_price"] = "unavailable"
    states["sensor.feed_in_price"] = "unavailable"
    data.prices_available = False
    data.general_price = 0.0
    data.feed_in_price = 0.0
    data.automation_ready = False
    data.automation_ready_missing = ["Price entities unavailable"]
    data.automation_ready_status = {
        **data.automation_ready_status,
        "prices_available": False,
    }

    tick(T0)
    if health_check_before_confirm:
        validator.check_all_entities()  # TickScheduler.handle_medium_tick
    tick(T0 + timedelta(seconds=READINESS_LOSS_CONFIRM_SECONDS))
    validator.check_all_entities()
    # An hour of outage, one evaluation a minute, health check every five.
    for minute in range(3, 63):
        if minute % 5 == 0:
            validator.check_all_entities()
        tick(T0 + timedelta(minutes=minute))

    assert controller.set_self_consumption.await_count >= 1, (
        "prices were unavailable for an hour and the battery was left in "
        f"{machine._commanded_mode.value}: the readiness fallback never wrote "
        "SELF_CONSUMPTION because the entity validator blocks every write while "
        "a REQUIRED entity (the price sensor itself) is unavailable"
    )
