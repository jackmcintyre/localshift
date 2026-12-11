"""Issue #1282: Tesla's midday hold, solar-only top-ups, and the late nudge.

Live shape (8-10 Dec 2026): in Self-Powered mode the Powerwall stops charging at
about 78% from mid-morning to early afternoon and exports the surplus. The
backstops read that as a shortfall and forced a grid-allowed boost, which
imported while solar was exporting either side of it.

Three behaviours, one class each:

* ``test_solar_topup.py`` - the runway question asked of surplus solar alone.
* ``TestSolarOnlyBoost`` - a boost or top-up toward target leaves the grid off
  when surplus covers it, and keeps today's grid-allowed boost when it does not.
* ``test_tesla_hold.py`` / ``TestHoldNudge`` - the hold is recognised, waited
  out, and released by a solar-only nudge as late as is safe, not at detection.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import BatteryMode
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.engine.types import OptimizerConfig, SlotContext
from custom_components.localshift.state.machine import StateMachine

_FACADE = "custom_components.localshift.engine.optimizer_facade"
T0 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)  # a midday hold, in UTC


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _slots(
    surplus_kw: float, minutes_to_dw: int, width: int = 5, solar_kw: float = 6.0
) -> list[SlotContext]:
    """Pre-DW slots with a flat surplus, then the DW-entry slot."""
    n = minutes_to_dw // width
    load_kw = solar_kw - surplus_kw
    out = []
    for i in range(n + 1):
        out.append(
            SlotContext(
                slot_index=i,
                timestamp_iso=(T0 + timedelta(minutes=i * width)).isoformat(),
                slot_interval_minutes=width,
                buy_price=0.2,
                sell_price=0.05,
                solar_kwh=solar_kw * width / 60.0,
                consumption_kwh=load_kw * width / 60.0,
                is_demand_window_entry=i == n,
            )
        )
    return out


def _config(**overrides) -> OptimizerConfig:
    defaults = dict(
        optimization_mode="self_consumption",
        demand_window_target_soc_pct=100.0,
        battery_capacity_kwh=13.5,
        charge_rate_kw=3.3,
        boost_charge_rate_kw=5.0,
        solar_charge_rate_kw=5.0,
        max_precharge_price=0.50,
        max_soc_pct=100.0,
        min_soc_pct=10.0,
        hard_target_floor=None,
        hard_floor_suppressed_by_solar=True,
        urgency_window_start_idx=0,
        terminal_penalty_idx=10,
        precharge_runway_margin_min=15.0,
        precharge_runway_slack_min=5.0,  # the runway arm wants to fire
        solar_topup_slack_min=None,
    )
    defaults.update(overrides)
    return OptimizerConfig(**defaults)


def _data(**overrides) -> CoordinatorData:
    data = CoordinatorData()
    data.active_mode = BatteryMode.SELF_CONSUMPTION
    data.soc = 78.0
    data.general_price = 0.20
    data.demand_window_active = False
    data.mode_decision_allowed = False
    data.mode_backstop_allowed = True
    data.battery_power_kw = 0.0
    data.grid_power_kw = -4.5  # exporting
    data.optimizer_decisions = [
        {
            "action": "hold",
            "timestamp_iso": "2020-01-01T00:00:00+00:00",
            "slot_interval_minutes": 9_999_999,
            "slot_index": 0,
            "grid_charge": False,
        }
    ]
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


def _result():
    return SimpleNamespace(terminal_shortfall_pct=0.0, dw_entry_soc_pct=100.0)


def _assign(facade, data, config, plan_mode=BatteryMode.SELF_CONSUMPTION, now=T0):
    with (
        patch(f"{_FACADE}.OptimizerSafetyGate") as gate,
        patch(
            f"{_FACADE}._derive_runtime_apply_plan",
            return_value={"battery_mode": plan_mode.value, "action": "x"},
        ),
        patch(f"{_FACADE}.dt_util.now", return_value=now),
    ):
        gate.return_value.check_admission.return_value = SimpleNamespace(
            allowed=True, block_reason=None
        )
        facade._assign_active_mode(data, _result(), config, {})


def _hold_recognised(facade, data, config):
    """Feed the hold signature for 15 minutes so the detector latches."""
    for minute in (0, 5, 10, 15):
        _assign(facade, data, config, now=T0 + timedelta(minutes=minute))


# ---------------------------------------------------------------------------
# Solar runway
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Solar-only boost
# ---------------------------------------------------------------------------


class TestSolarOnlyBoost:
    def test_runway_backstop_with_surplus_keeps_grid_off(self):
        """Surplus covers the charge: the boost leaves the grid switch off."""
        data = _data(soc=60.0, battery_power_kw=-2.0)  # charging, so no hold
        _assign(OptimizerFacade(), data, _config(solar_topup_slack_min=40.0))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is True

    def test_runway_backstop_without_surplus_allows_grid_as_today(self):
        """Solar cannot reach target in the runway left: grid allowed, as before."""
        data = _data(soc=60.0, battery_power_kw=-2.0)
        _assign(OptimizerFacade(), data, _config(solar_topup_slack_min=None))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_planned_top_up_in_urgency_window_becomes_solar_only(self):
        data = _data(soc=85.0, battery_power_kw=-2.0, mode_decision_allowed=True)
        cfg = _config(solar_topup_slack_min=30.0, precharge_runway_slack_min=60.0)
        _assign(OptimizerFacade(), data, cfg, plan_mode=BatteryMode.GRID_CHARGING)
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True

    def test_planned_charge_before_urgency_window_is_left_alone(self):
        """An overnight or cheap-price charge is the planner's cost call."""
        data = _data(soc=40.0, battery_power_kw=-2.0, mode_decision_allowed=True)
        cfg = _config(
            solar_topup_slack_min=30.0,
            precharge_runway_slack_min=600.0,
            urgency_window_start_idx=5,
        )
        _assign(OptimizerFacade(), data, cfg, plan_mode=BatteryMode.GRID_CHARGING)
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_planned_top_up_without_surplus_keeps_grid(self):
        data = _data(soc=85.0, battery_power_kw=-2.0, mode_decision_allowed=True)
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=60.0)
        _assign(OptimizerFacade(), data, cfg, plan_mode=BatteryMode.GRID_CHARGING)
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_any_other_commit_clears_the_flag(self):
        data = _data(
            soc=85.0,
            battery_power_kw=-2.0,
            mode_decision_allowed=True,
            boost_solar_only=True,
        )
        cfg = _config(precharge_runway_slack_min=600.0)
        _assign(OptimizerFacade(), data, cfg, plan_mode=BatteryMode.SELF_CONSUMPTION)
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.boost_solar_only is False


# ---------------------------------------------------------------------------
# Hold detector
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Hold handling in the facade
# ---------------------------------------------------------------------------


class TestHoldNudge:
    def test_hold_is_logged_and_waited_out_not_boosted(self):
        """Detected at 15 min with plenty of solar runway: nothing fires, even
        though the runway arm's own conditions are met."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)

        assert data.tesla_hold_active is True
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.optimizer_precharge_backstop_active is False
        assert any("Tesla hold recognised" in e["reason"] for e in data.decision_log)

    def test_planned_charge_is_held_back_while_waiting(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=600.0)
        _hold_recognised(facade, data, cfg)
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.tesla_hold_active is True
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.debug_plan_mode_pending == BatteryMode.GRID_CHARGING.value

    def test_nudge_fires_late_not_at_detection(self):
        """Slack runs down while held; the nudge fires only once it is under the
        15-minute margin, and it is solar-only."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION

        for minute, slack in ((60, 90.0), (120, 30.0), (130, 16.0)):
            cfg.solar_topup_slack_min = slack
            _assign(facade, data, cfg, now=T0 + timedelta(minutes=minute))
            assert data.active_mode == BatteryMode.SELF_CONSUMPTION, minute

        cfg.solar_topup_slack_min = 12.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=135))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "tesla_hold_nudge"
        assert data.boost_solar_only is True
        assert any("solar-only boost" in e["reason"] for e in data.decision_log)

    def test_nudge_holds_after_charging_ends_the_hold(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert data.active_mode == BatteryMode.BOOST_CHARGING

        # The boost lifts SOC off the plateau, which ends the hold itself.
        data.soc, data.battery_power_kw, data.grid_power_kw = 90.0, -4.5, 0.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=150))
        assert data.tesla_hold_active is False
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True

    def test_nudge_hands_over_to_grid_when_solar_fails(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert data.boost_solar_only is True

        # Cloud: surplus no longer covers the gap. The runway arm takes over with
        # grid allowed, in the same cycle.
        cfg.solar_topup_slack_min = None
        data.soc, data.battery_power_kw, data.grid_power_kw = 85.0, -2.0, 0.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=145))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_nudge_ends_at_target(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=600.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert facade._nudge_holding is True

        data.soc = 100.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=170))
        assert facade._nudge_holding is False
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION

    def test_held_but_solar_cannot_reach_target_keeps_todays_backstop(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=None)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is True
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_demand_window_resets_hold_and_nudge(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        data.demand_window_active = True
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=200))
        assert data.tesla_hold_active is False
        assert facade._nudge_holding is False

    def test_out_of_lock_does_not_advance_the_detector(self):
        facade = OptimizerFacade()
        data = _data(mode_backstop_allowed=False)
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        assert facade._tesla_hold.candidate_since is None
        assert data.tesla_hold_active is False

    def test_decision_log_stays_capped(self):
        data = _data()
        data.decision_log = [{"reason": str(i)} for i in range(50)]
        OptimizerFacade._log_decision(data, "Tesla hold recognised")
        assert len(data.decision_log) == 50
        assert data.decision_log[-1]["reason"] == "Tesla hold recognised"

    def test_a_failing_check_degrades_to_no_hold(self):
        facade = OptimizerFacade()
        data = _data()
        facade._tesla_hold = MagicMock()
        facade._tesla_hold.update.side_effect = RuntimeError("boom")
        assert facade._tesla_hold_mode(data, _config()) == (None, False)


# ---------------------------------------------------------------------------
# Hardware side: the boost write and the health check read the flag
# ---------------------------------------------------------------------------


@pytest.fixture
def machine():
    controller = MagicMock()
    controller.set_boost_charge = AsyncMock(return_value=True)
    return StateMachine(
        controller,
        MagicMock(),
        lambda key: False,
        lambda key, default=None: default,
        MagicMock(),
    )


class TestSolarOnlyHardware:
    @pytest.mark.parametrize(("solar_only", "grid"), [(True, False), (False, True)])
    def test_boost_config_and_expected_state(self, machine, solar_only, grid):
        data = _data(boost_solar_only=solar_only)
        assert machine._build_boost_charging_config(data).grid_charging_allowed is grid
        expected = machine._get_expected_state_for_mode(
            BatteryMode.BOOST_CHARGING, data
        )
        assert expected == ("autonomous", 100, expected[2], grid)

    def test_expected_state_without_data_is_grid_allowed(self, machine):
        assert machine._get_expected_state_for_mode(BatteryMode.BOOST_CHARGING)[3]

    @pytest.mark.asyncio
    async def test_boost_transition_passes_the_grid_flag(self, machine):
        data = _data(boost_solar_only=True)
        config = machine._build_boost_charging_config(data)
        await machine._execute_boost_charging_transition(data, config, False)
        machine._battery_controller.set_boost_charge.assert_awaited_once_with(
            data, False, grid_charging=False
        )
