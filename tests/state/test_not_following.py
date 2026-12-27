"""Issues #1277 and #1418: say so when the battery is not following.

Report only. The rules: the battery exports over 1 kW while its own settings do
not let it, after those settings have been unchanged for 10 minutes, for 3
minutes; or Tesla Storm Watch is active. Every number here is synthetic.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.localshift.binary_sensor import BatteryNotFollowingSensor
from custom_components.localshift.const import (
    CONF_TESLEMETRY_ALLOW_EXPORT,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_GRID_POWER,
    CONF_TESLEMETRY_OPERATION_MODE,
    CONF_TESLEMETRY_STORM_WATCH,
    DEFAULT_ENTITY_IDS,
)
from custom_components.localshift.coordinator import LocalShiftCoordinator
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.coordinator.entity_monitor import EntityMonitor
from custom_components.localshift.coordinator.tick_scheduler import TickScheduler
from custom_components.localshift.sensors.optimizer import OptimizerSummarySensor
from custom_components.localshift.services.evaluation_dispatcher import (
    EvaluationDispatcher,
)
from custom_components.localshift.state.machine import StateMachine
from custom_components.localshift.state.not_following import NotFollowingDetector
from custom_components.localshift.state.reader import StateReader

START = datetime(2026, 1, 10, 9, 0, tzinfo=UTC)

FOLLOWING = {
    "operation_mode": "self_consumption",
    "allow_export": "pv_only",
    "battery_power_available": True,
    "battery_power_kw": 0.0,
    "grid_power_available": True,
    "grid_power_kw": -2.0,
    "storm_watch_active": False,
}
DRAINING = {"battery_power_kw": 2.5, "grid_power_kw": -4.0}
QUIET = {"battery_power_kw": 0.0, "grid_power_kw": -2.0}


class Rig:
    """One detector and its data, sampled once a minute like the fast tick."""

    def __init__(self) -> None:
        self.detector = NotFollowingDetector()
        self.data = CoordinatorData()
        self.now = START
        self.changes: list[tuple[int, str | None]] = []
        self.set(**FOLLOWING)

    def set(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.data, name, value)

    def run(self, minutes: int, **fields) -> str | None:
        self.set(**fields)
        for _ in range(minutes):
            before = self.reason
            self.detector.update(self.data, self.now)
            if self.reason != before:
                self.changes.append((self.minute, self.reason))
            self.now += timedelta(minutes=1)
        return self.reason

    @property
    def minute(self) -> int:
        return int((self.now - START).total_seconds() // 60)

    @property
    def reason(self) -> str | None:
        return self.data.battery_not_following_reason


@pytest.fixture
def rig() -> Rig:
    """A rig whose battery has been following long enough to have settled."""
    rig = Rig()
    rig.run(20)
    return rig


class TestSelfDraining:
    def test_reported_after_three_minutes(self, rig):
        assert rig.run(3, **DRAINING) is None
        assert rig.run(1) == "self_draining"
        assert rig.data.battery_not_following_since == START + timedelta(minutes=23)

    def test_a_dip_restarts_the_three_minutes(self, rig):
        rig.run(2, **DRAINING)
        rig.run(1, **QUIET)
        assert rig.run(3, **DRAINING) is None
        assert rig.run(1) == "self_draining"

    @pytest.mark.parametrize(
        "fields",
        [
            {"battery_power_kw": 1.0},
            {"battery_power_kw": -3.0},
            {"grid_power_kw": -1.0},
            {"grid_power_kw": 3.0},
            {"allow_export": "battery_ok"},
            {"allow_export": ""},
            {"operation_mode": ""},
            {"battery_power_available": False},
            {"grid_power_available": False},
            {"entity_health": {CONF_TESLEMETRY_BATTERY_POWER: {"status": "stale"}}},
        ],
    )
    def test_not_reported_unless_every_reading_says_so(self, rig, fields):
        assert rig.run(30, **{**DRAINING, **fields}) is None
        assert rig.changes == []

    def test_just_over_a_kilowatt_each_way_counts(self, rig):
        assert rig.run(4, battery_power_kw=1.1, grid_power_kw=-1.1) == "self_draining"

    def test_a_change_of_export_setting_alone_restarts_the_wait(self, rig):
        rig.run(20, allow_export="battery_ok")
        rig.set(allow_export="pv_only", **DRAINING)
        assert rig.run(13) is None
        assert rig.run(1) == "self_draining"

    def test_export_setting_never_counts_too(self, rig):
        assert rig.run(20, **DRAINING, allow_export="never") == "self_draining"

    def test_a_commanded_export_never_counts(self, rig):
        """LocalShift's own exports set battery_ok, before and after settling."""
        assert (
            rig.run(
                60, **DRAINING, operation_mode="autonomous", allow_export="battery_ok"
            )
            is None
        )
        # The export ends; the battery takes a few minutes to stop.
        rig.set(operation_mode="self_consumption", allow_export="pv_only")
        assert rig.run(9) is None
        assert rig.run(30, **QUIET) is None
        assert rig.changes == []

    def test_the_run_out_after_a_boost_does_not_count(self, rig):
        rig.run(20, operation_mode="autonomous")
        assert rig.run(12, operation_mode="self_consumption", **DRAINING) is None
        assert rig.run(30, **QUIET) is None

    def test_reported_once_the_settings_have_settled(self, rig):
        rig.set(operation_mode="autonomous", **DRAINING)
        assert rig.run(13) is None
        assert rig.run(1) == "self_draining"

    def test_a_blip_in_the_settings_does_not_restart_the_wait(self, rig):
        rig.run(1, operation_mode="", allow_export="")
        rig.set(operation_mode="self_consumption", allow_export="pv_only")
        assert rig.run(4, **DRAINING) == "self_draining"

    def test_stays_on_while_a_commanded_charge_is_ignored(self, rig):
        rig.run(4, **DRAINING)
        assert rig.run(30, operation_mode="autonomous") == "self_draining"
        assert rig.run(30, operation_mode="self_consumption") == "self_draining"
        assert rig.changes == [(23, "self_draining")]

    def test_short_dips_do_not_flap(self, rig):
        rig.run(4, **DRAINING)
        for _ in range(5):
            assert rig.run(4, **QUIET) == "self_draining"
            assert rig.run(1, **DRAINING) == "self_draining"
        assert len(rig.changes) == 1

    def test_clears_five_minutes_after_the_battery_follows(self, rig):
        rig.run(4, **DRAINING)
        assert rig.run(4, **QUIET) == "self_draining"
        assert rig.run(1) is None
        assert rig.data.battery_not_following_since is None

    def test_unreadable_readings_clear_it_and_never_raise_it(self, rig):
        rig.run(4, **DRAINING)
        assert rig.run(6, grid_power_available=False) is None
        assert rig.run(30) is None


class TestStormWatch:
    def test_reported_at_once_and_cleared_five_minutes_after(self, rig):
        assert rig.run(1, storm_watch_active=True) == "storm_watch"
        assert rig.data.battery_not_following_since == START + timedelta(minutes=20)
        assert rig.run(150) == "storm_watch"
        assert rig.run(4, storm_watch_active=False) == "storm_watch"
        assert rig.run(1) is None

    def test_an_unknown_flag_says_nothing(self, rig):
        assert rig.run(30, storm_watch_active=None) is None

    def test_a_stale_flag_says_nothing(self, rig):
        health = {CONF_TESLEMETRY_BATTERY_POWER: {"status": "stale"}}
        assert rig.run(30, storm_watch_active=True, entity_health=health) is None

    def test_storm_watch_takes_over_from_a_drain(self, rig):
        rig.run(10, **DRAINING)
        assert rig.run(1, storm_watch_active=True) == "storm_watch"
        assert rig.data.battery_not_following_since == START + timedelta(minutes=30)

    def test_a_drain_after_a_storm_is_timed_from_its_own_start(self, rig):
        rig.run(10, storm_watch_active=True)
        assert rig.run(3, storm_watch_active=False, **DRAINING) == "storm_watch"
        assert rig.run(1) == "self_draining"
        assert rig.data.battery_not_following_since == START + timedelta(minutes=33)


class TestReportOnly:
    def test_nothing_else_on_the_data_changes(self, rig):
        written = {"battery_not_following_reason", "battery_not_following_since"}
        rig.set(**DRAINING)
        for storm in (False, True, False):
            rig.data.storm_watch_active = storm
            before = asdict(rig.data)
            for _ in range(15):
                rig.detector.update(rig.data, rig.now)
                rig.now += timedelta(minutes=1)
            after = asdict(rig.data)
            assert {k for k in after if after[k] != before[k]} <= written

    def test_nothing_that_decides_or_commands_reads_it(self):
        root = Path(__file__).parents[2] / "custom_components" / "localshift"
        users = {
            str(path.relative_to(root))
            for path in root.rglob("*.py")
            if "not_following" in path.read_text()
        }
        assert users == {
            "binary_sensor.py",
            "coordinator/data.py",
            "coordinator/tick_scheduler.py",
            "sensors/optimizer.py",
            "state/not_following.py",
            "utils/entity_configs.py",
        }


async def test_from_real_states_to_the_entities(tmp_path):
    """Real HA states, read by the real reader on the real fast tick."""
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(data={}, options={}, entry_id="e1")
    coordinator = MagicMock()
    coordinator.data = CoordinatorData()
    coordinator.data.optimizer_summary = {"enabled": True, "success": True}
    coordinator._state_reader = StateReader(hass, entry, MagicMock())
    coordinator.entity_monitor = EntityMonitor(coordinator)
    coordinator.evaluation_dispatcher = None
    scheduler = TickScheduler(coordinator)
    scheduler._accumulate_costs = MagicMock()
    scheduler._is_in_startup_grace = MagicMock(return_value=False)
    for key, value in {
        CONF_TESLEMETRY_OPERATION_MODE: "self_consumption",
        CONF_TESLEMETRY_ALLOW_EXPORT: "pv_only",
        CONF_TESLEMETRY_BATTERY_POWER: "2.5",
        CONF_TESLEMETRY_GRID_POWER: "-4.0",
        CONF_TESLEMETRY_STORM_WATCH: "off",
    }.items():
        hass.states.async_set(DEFAULT_ENTITY_IDS[key], value)

    sensor = BatteryNotFollowingSensor(coordinator, entry)
    summary = OptimizerSummarySensor(coordinator, entry)

    def publish():
        sensor._update_from_coordinator()
        summary._update_from_coordinator()
        return sensor.is_on, summary.native_value, summary.extra_state_attributes

    on, state, attributes = publish()
    assert (on, state) == (False, "success")
    assert "battery_not_following" not in attributes
    assert sensor.extra_state_attributes == {
        "reason": None,
        "since": None,
        "description": "Nothing detected",
    }
    assert summary.icon == "mdi:check-circle-outline"

    for minute in range(14):
        scheduler.handle_fast_tick(START + timedelta(minutes=minute))

    on, state, attributes = publish()
    # The state stays "success": it says the solve ran, and consumers test it.
    assert (on, state) == (True, "success")
    assert attributes["battery_not_following"] == "self_draining"
    assert summary.icon == "mdi:alert-outline"
    assert sensor.extra_state_attributes["reason"] == "self_draining"
    assert datetime.fromisoformat(sensor.extra_state_attributes["since"]) == (
        START + timedelta(minutes=13)
    )
    assert "not set to export" in sensor.extra_state_attributes["description"]

    hass.states.async_set(DEFAULT_ENTITY_IDS[CONF_TESLEMETRY_STORM_WATCH], "on")
    scheduler.handle_fast_tick(START + timedelta(minutes=14))
    publish()
    assert sensor.extra_state_attributes["reason"] == "storm_watch"
    assert "Storm Watch" in sensor.extra_state_attributes["description"]
    await hass.async_stop(force=True)


DASHBOARD = (
    Path(__file__).parents[2] / "custom_components" / "localshift" / "dashboard.yaml"
)
ENTITY = "binary_sensor.localshift_battery_not_following"


@pytest.mark.parametrize(
    ("state", "reason", "headline"),
    [
        ("off", None, None),
        ("unavailable", None, None),
        ("on", "self_draining", "The battery is not following the plan."),
        ("on", "storm_watch", "The battery may not be following the plan."),
    ],
)
async def test_the_dashboard_warning(tmp_path, state, reason, headline):
    """Firm for a drain; hedged for Storm Watch, which does not prove it."""
    (card,) = [
        card["content"]
        for view in yaml.safe_load(DASHBOARD.read_text())["views"]
        for section in view["sections"]
        for card in section.get("cards", [])
        if card["type"] == "markdown" and ENTITY in card["content"]
    ]
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(
        ENTITY,
        state,
        {
            "reason": reason,
            "since": "2026-01-10T09:30:00+00:00" if reason else None,
            "description": "Why.",
        },
    )
    shown = Template(card, hass).async_render(parse_result=False)
    if headline is None:
        assert "following the plan" not in shown
    else:
        assert f"**{headline}** Why. Since 09:30." in shown
    await hass.async_stop(force=True)


def _coordinator(hass: HomeAssistant) -> LocalShiftCoordinator:
    """A real coordinator with what the fast tick reads through."""
    entry = MagicMock(data={}, options={}, entry_id="e1")
    coordinator = LocalShiftCoordinator(hass, entry)
    coordinator._state_reader = StateReader(hass, entry, MagicMock())
    coordinator._entity_monitor = EntityMonitor(coordinator)
    coordinator._state_machine = StateMachine(
        MagicMock(),
        MagicMock(),
        lambda key: False,
        lambda key, default=None: default,
        MagicMock(),
    )
    coordinator._computation_engine = MagicMock()
    coordinator._tick_scheduler = TickScheduler(coordinator)
    for key, value in {
        CONF_TESLEMETRY_OPERATION_MODE: "self_consumption",
        CONF_TESLEMETRY_ALLOW_EXPORT: "pv_only",
        CONF_TESLEMETRY_BATTERY_POWER: "2.5",
        CONF_TESLEMETRY_GRID_POWER: "-4.0",
    }.items():
        hass.states.async_set(DEFAULT_ENTITY_IDS[key], value)
    return coordinator


class TestOnTheRealTick:
    async def test_the_evaluation_publishes_it(self, tmp_path):
        """No notify of its own: the evaluation the tick dispatches does it."""
        hass = HomeAssistant(str(tmp_path))
        coordinator = _coordinator(hass)
        coordinator._evaluation_dispatcher = EvaluationDispatcher(
            hass,
            coordinator.get_entity_id,
            coordinator._read_all_external_state,
            coordinator.notify_listeners,
            coordinator._evaluate_state_machine,
            coordinator._state_machine,
            timedelta(minutes=10),
        )
        sensor = BatteryNotFollowingSensor(coordinator, coordinator.entry)
        seen: list[bool] = []

        def publish() -> None:
            sensor._update_from_coordinator()
            seen.append(sensor.is_on)

        coordinator.async_add_listener(publish)
        for minute in range(14):
            coordinator._handle_fast_tick(START + timedelta(minutes=minute))
            await hass.async_block_till_done()
            assert seen[-1] is (minute == 13)
        await hass.async_stop(force=True)

    async def test_the_tick_calls_no_listener_itself(self, tmp_path):
        """A listener that raises must not cost the minute its evaluation."""
        hass = HomeAssistant(str(tmp_path))
        coordinator = _coordinator(hass)
        coordinator._evaluation_dispatcher = MagicMock()
        listener = MagicMock(side_effect=RuntimeError("boom"))
        coordinator.async_add_listener(listener)
        for minute in range(14):
            coordinator._handle_fast_tick(START + timedelta(minutes=minute))
        assert coordinator.data.battery_not_following_reason == "self_draining"
        assert coordinator._evaluation_dispatcher.on_fast_tick.call_count == 14
        listener.assert_not_called()
        await hass.async_stop(force=True)

    async def test_a_broken_check_is_logged_once_and_costs_nothing(
        self, tmp_path, caplog
    ):
        hass = HomeAssistant(str(tmp_path))
        coordinator = _coordinator(hass)
        coordinator._evaluation_dispatcher = MagicMock()
        with patch.object(
            NotFollowingDetector, "update", side_effect=RuntimeError("boom")
        ):
            for minute in range(3):
                coordinator._handle_fast_tick(START + timedelta(minutes=minute))
        assert coordinator._evaluation_dispatcher.on_fast_tick.call_count == 3
        logged = [
            record
            for record in caplog.records
            if "battery is following" in record.getMessage()
        ]
        assert len(logged) == 1
        assert logged[0].exc_info is not None
        await hass.async_stop(force=True)
