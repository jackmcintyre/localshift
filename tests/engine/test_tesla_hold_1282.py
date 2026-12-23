"""Issue #1282: Tesla's midday hold, solar-only top-ups, and the late nudge.

Live shape (8-10 Dec 2026): in Self-Powered mode the Powerwall stops charging at
about 78% from mid-morning to early afternoon and exports the surplus. The
backstops read that as a shortfall and forced a grid-allowed boost, which
imported while solar was exporting either side of it.

Behaviours:

* ``test_solar_topup.py`` - the runway question asked of surplus solar alone.
* ``TestBackstopsUnchanged`` - the backstops and planned top-ups behave as on
  main, grid allowed.
* ``test_tesla_hold.py`` / ``TestHoldNudge`` - the hold is recognised, waited
  out, and released by a solar-only nudge as late as is safe, not at detection;
  the nudge is gated like main's backstops (spike, ceiling, negative price).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import DEFAULT_ENTITY_IDS, BatteryMode
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.engine.types import OptimizerConfig, SlotContext
from custom_components.localshift.integration.controller import BatteryController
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
        precharge_runway_slack_min=600.0,  # grid runway not armed unless a test says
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


class TestBackstopsUnchanged:
    def test_runway_arm_always_allows_grid(self):
        """The grid runway arm is the floor: even with surplus forecast to cover
        the gap, once grid slack is under the margin the grid is allowed. Its
        job is the case where the forecast is wrong (28 Jul)."""
        data = _data(soc=60.0, battery_power_kw=-2.0)  # charging, so no hold
        cfg = _config(solar_topup_slack_min=40.0, precharge_runway_slack_min=5.0)
        _assign(OptimizerFacade(), data, cfg)
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_runway_backstop_without_surplus_allows_grid_as_today(self):
        """Solar cannot reach target in the runway left: grid allowed, as before."""
        data = _data(soc=60.0, battery_power_kw=-2.0)
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=5.0)
        _assign(OptimizerFacade(), data, cfg)
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_planned_top_up_in_urgency_window_keeps_the_grid(self):
        """No solar-only conversion of planned top-ups: main's behaviour."""
        data = _data(soc=85.0, battery_power_kw=-2.0, mode_decision_allowed=True)
        cfg = _config(solar_topup_slack_min=30.0, precharge_runway_slack_min=60.0)
        _assign(OptimizerFacade(), data, cfg, plan_mode=BatteryMode.GRID_CHARGING)
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_precharge_backstop_is_never_solar_only(self):
        facade = OptimizerFacade()
        data = _data(soc=60.0, battery_power_kw=-2.0)
        cfg = _config(solar_topup_slack_min=60.0)
        with patch.object(
            facade, "_precharge_backstop_mode", return_value=BatteryMode.BOOST_CHARGING
        ):
            _assign(facade, data, cfg)
        assert data.debug_mode_source == "precharge_backstop"
        assert data.boost_solar_only is False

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

    def test_margin_zero_keeps_main_behaviour_for_a_planned_top_up(self):
        """Review round 2 repro. At margin 0 there is no grid floor, so a wrong
        "solar reaches" forecast must not turn a planned top-up solar-only:
        SOC stays flat at 78 for 55 minutes and main keeps the grid on."""
        facade = OptimizerFacade()
        data = _data(soc=78.0, battery_power_kw=-2.0, mode_decision_allowed=True)
        cfg = _config(solar_topup_slack_min=60.0, precharge_runway_margin_min=0.0)
        for minute in range(0, 56, 5):
            _assign(
                facade,
                data,
                cfg,
                plan_mode=BatteryMode.GRID_CHARGING,
                now=T0 + timedelta(minutes=minute),
            )
            assert data.active_mode == BatteryMode.GRID_CHARGING, minute
            assert data.boost_solar_only is False, minute


# ---------------------------------------------------------------------------
# Hold detector
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Hold handling in the facade
# ---------------------------------------------------------------------------


class TestHoldNudge:
    def test_hold_is_logged_and_waited_out_not_boosted(self):
        """Detected at 15 min with plenty of solar and grid runway: nothing fires."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)

        assert data.tesla_hold_active is True
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.optimizer_precharge_backstop_active is False
        assert any("Tesla hold recognised" in e["reason"] for e in data.decision_log)

    @pytest.mark.parametrize(
        "lost",
        [("battery",), ("grid",), ("battery", "grid")],
        ids=["battery", "grid", "both"],
    )
    def test_a_hold_ends_at_target_with_power_unreadable(self, lost):
        """#1312: kept past target, it re-latched the nudge every minute."""
        facade = OptimizerFacade()
        data = _data(soc=99.0)
        cfg = _config(solar_topup_slack_min=10.0)
        _hold_recognised(facade, data, cfg)
        for sensor in lost:
            setattr(data, f"{sensor}_power_available", False)

        modes = [data.active_mode]
        for minute in range(16, 36):
            if data.active_mode == BatteryMode.BOOST_CHARGING:
                data.soc = min(100.0, data.soc + 0.5)
            _assign(facade, data, cfg, now=T0 + timedelta(minutes=minute))
            modes.append(data.active_mode)

        changes = sum(a != b for a, b in zip(modes, modes[1:], strict=False))
        assert data.soc == 100.0
        assert data.tesla_hold_active is False
        assert changes <= 2
        assert modes[-1] == BatteryMode.SELF_CONSUMPTION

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

    def test_unknown_slack_in_a_hold_waits_instead_of_grid_charging(self):
        """The 21 Dec sequence: hold recognised, solar slack unknown (forecast
        surplus cannot reach target), then the plan adds a cheap grid charge."""
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=600.0)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is True
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.debug_plan_mode_pending == BatteryMode.GRID_CHARGING.value
        assert data.tesla_hold_branch == "wait"
        assert data.tesla_hold_slack_min is None

    def test_unknown_slack_wait_still_yields_to_the_runway_backstop(self):
        """A true shortfall: the runway arm fires first and the grid is allowed."""
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=5.0)
        _hold_recognised(facade, data, cfg)
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is False
        assert data.tesla_hold_branch == "backstop"

    def test_unknown_slack_then_a_number_under_the_margin_still_nudges(self):
        facade = OptimizerFacade()
        data = _data()
        _hold_recognised(facade, data, _config(solar_topup_slack_min=None))
        assert data.tesla_hold_branch == "wait"
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=5.0),
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True

    def test_hold_branch_is_logged_once_per_change_and_exposed(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=20))
        lines = [e["reason"] for e in data.decision_log if "hold branch" in e["reason"]]
        assert lines == ["Tesla hold branch: wait (solar top-up slack 150 min)."]
        assert data.tesla_hold_branch == "wait"
        assert data.tesla_hold_slack_min == 150.0
        facade._clear_hold(data, "test")
        assert data.tesla_hold_branch is None

    def test_branch_names(self):
        facade = OptimizerFacade()
        branch = facade._unlatched_hold_branch
        assert branch(False, False, 15.0, 30.0, False, True) == "no_hold"
        assert branch(True, True, 15.0, 30.0, False, True) == "backstop"
        assert branch(True, False, 0.0, 30.0, False, True) == "margin_off"
        assert branch(True, False, 15.0, 30.0, True, True) == "blind"
        assert branch(True, False, 15.0, 30.0, False, False) == "not_permitted"
        assert branch(True, False, 15.0, None, False, True, 20.0) == "wait"
        assert branch(True, False, 15.0, None, False, True, 5.0) == "deadband"
        assert branch(True, False, 15.0, None, False, True, None) == "deadband"
        assert branch(True, False, 15.0, 5.0, False, True) == "nudge"
        assert branch(True, False, 15.0, 15.0, False, True) == "nudge"
        assert branch(True, False, 15.0, 15.1, False, True) == "wait"
        facade._nudge_spent = True
        assert branch(True, False, 15.0, 30.0, False, True) == "spent"

    def test_unknown_slack_inside_the_backstop_deadband_lets_the_plan_charge(self):
        """Hold at 96% of a 100% target, slack unknown all afternoon: neither
        backstop acts on a gap of 5 points or less, so waiting would enter the
        window short. The plan's charge goes ahead, as on main."""
        facade = OptimizerFacade()
        data = _data(general_price=0.10, soc=96.0)
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=600.0)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is True
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.tesla_hold_branch == "deadband"

    def test_latched_nudge_whose_slack_turns_unknown_waits_not_grid_charges(self):
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        _hold_recognised(facade, data, _config(solar_topup_slack_min=150.0))
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=5.0),
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=None),
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=25),
        )
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.boost_solar_only is False

    def test_latched_nudge_whose_slack_turns_unknown_in_the_deadband_charges(self):
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        _hold_recognised(facade, data, _config(solar_topup_slack_min=150.0))
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=5.0),
            now=T0 + timedelta(minutes=20),
        )
        data.soc = 97.0
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=None),
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=25),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING

    def test_nudge_gets_first_chance_when_the_runway_arm_ties_it(self):
        """Today's race: runway slack 14 under the 15 margin, solar slack exactly
        15. The solar-only nudge fires, not the grid-allowed runway boost."""
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        _hold_recognised(
            facade,
            data,
            _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=600.0),
        )
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=15.0, precharge_runway_slack_min=14.0),
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True
        assert data.debug_mode_source == "tesla_hold_nudge"
        assert facade._nudge_spent is False

    def test_runway_arm_still_wins_when_solar_slack_is_above_the_margin(self):
        facade = OptimizerFacade()
        data = _data(general_price=0.10)
        _hold_recognised(
            facade,
            data,
            _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=600.0),
        )
        _assign(
            facade,
            data,
            _config(solar_topup_slack_min=40.0, precharge_runway_slack_min=14.0),
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is False
        assert data.debug_mode_source == "runway_backstop"

    def test_a_flickering_branch_is_not_logged_every_cycle(self):
        facade = OptimizerFacade()
        data = _data()
        waiting = _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=600.0)
        blind = _config(solar_topup_slack_min=150.0, precharge_runway_slack_min=None)
        _hold_recognised(facade, data, waiting)
        for i in range(2):  # the first branch settles and is logged
            _assign(facade, data, waiting, now=T0 + timedelta(minutes=16 + i))
        before = len([e for e in data.decision_log if "hold branch" in e["reason"]])
        for i in range(10):
            _assign(
                facade,
                data,
                blind if i % 2 else waiting,
                now=T0 + timedelta(minutes=20 + i),
            )
        after = len([e for e in data.decision_log if "hold branch" in e["reason"]])
        assert after == before
        for i in range(3):
            _assign(facade, data, blind, now=T0 + timedelta(minutes=40 + i))
        assert data.tesla_hold_branch == "blind"
        lines = [e["reason"] for e in data.decision_log if "hold branch" in e["reason"]]
        assert lines[-1].startswith("Tesla hold branch: blind")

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
        cfg.precharge_runway_slack_min = 5.0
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
        cfg = _config(solar_topup_slack_min=None, precharge_runway_slack_min=5.0)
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

    def test_grid_floor_overrides_the_hold_wait(self):
        """Waiting out the hold never delays grid past the old runway arm."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION

        cfg.precharge_runway_slack_min = 5.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=20))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False

    def test_tesla_ignores_the_nudge_grid_comes_on_at_the_floor(self):
        """SOC stays flat after the solar-only nudge (Tesla ignores it, or a cloud
        the forecast missed). The runway arm fires as on main, and the nudge latch
        ends for good."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert data.debug_mode_source == "tesla_hold_nudge"

        cfg.precharge_runway_slack_min = 40.0  # flat SOC, runway running down
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=150))
        assert data.boost_solar_only is True

        cfg.precharge_runway_slack_min = 14.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=175))
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.debug_mode_source == "runway_backstop"
        assert data.boost_solar_only is False
        assert facade._nudge_holding is False  # ended, not paused

    def test_nudge_does_not_resume_after_the_arm_lets_go(self):
        """Round 4: a backstop firing ends the nudge for good. When the arm
        releases (inside its deadband) the plan decides, as on main: no solar-only
        BOOST is re-committed over a boost whose mode would not change, so the
        grid stays allowed through the next decision."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        cfg.precharge_runway_slack_min = 14.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=175))
        assert data.debug_mode_source == "runway_backstop"

        cfg.precharge_runway_slack_min = 600.0  # the arm lets go
        data.mode_decision_allowed = True
        for minute in (185, 190, 195):
            _assign(
                facade,
                data,
                cfg,
                plan_mode=BatteryMode.GRID_CHARGING,
                now=T0 + timedelta(minutes=minute),
            )
            assert data.debug_mode_source != "tesla_hold_nudge", minute
            assert data.boost_solar_only is False, minute
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert facade._nudge_holding is False

    def test_an_ended_nudge_relatches_only_after_a_fresh_detection(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        cfg.precharge_runway_slack_min = 14.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=145))
        assert facade._nudge_holding is False

        cfg.precharge_runway_slack_min = 600.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=150))
        assert facade._nudge_holding is False  # same hold: no re-latch
        assert facade._nudge_spent is True

        # The hold ends (signature gone long enough) and is detected afresh.
        data.battery_power_kw, data.grid_power_kw = -3.0, 0.0
        for minute in range(155, 175, 5):
            _assign(facade, data, cfg, now=T0 + timedelta(minutes=minute))
        assert facade._tesla_hold.held is False
        assert facade._nudge_spent is False
        data.battery_power_kw, data.grid_power_kw = 0.0, -4.5
        for minute in range(175, 200, 5):
            _assign(facade, data, cfg, now=T0 + timedelta(minutes=minute))
        assert facade._tesla_hold.held is True
        assert facade._nudge_holding is True

    def test_slack_none_prevents_latching_and_does_not_hold_back_the_plan(self):
        """Runway slack None (e.g. SOC 14.995... at target 100) leaves the arm
        blind: no nudge, no wait, so a planned grid top-up goes ahead as on main."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=10.0, precharge_runway_slack_min=None)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is True
        assert facade._nudge_holding is False
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_blind_cycle_keeps_the_latched_nudge(self):
        """Runway slack None is transient as SOC moves, so a latched nudge and its
        solar-only BOOST carry on through it."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert facade._nudge_holding is True

        cfg.precharge_runway_slack_min = None
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=145))
        assert facade._nudge_holding is True
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is True

    def test_planned_grid_charging_wins_on_a_blind_cycle(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))

        cfg.precharge_runway_slack_min = None
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=145),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False
        assert facade._nudge_holding is True  # kept; resumes when the plan lets go
        assert data.debug_mode_source == "tesla_hold_plan_wins"

        _assign(facade, data, cfg, now=T0 + timedelta(minutes=150))
        assert data.debug_mode_source == "tesla_hold_nudge"
        assert data.boost_solar_only is True

    def _latched(self, facade, data, cfg):
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert facade._nudge_holding is True

    def test_flickering_blind_slack_does_not_flap_a_planned_grid_charge(self):
        """Round 5 major: slack reads None on scattered SOC values. Once a planned
        grid charge has won a blind cycle it keeps winning while the plan keeps
        charging, so the mode does not alternate GRID / solar-only BOOST."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        self._latched(facade, data, cfg)
        data.mode_decision_allowed = True

        commits = []
        for n, minute in enumerate(range(145, 185, 2)):
            cfg.precharge_runway_slack_min = None if n % 2 == 0 else 600.0
            before = (data.active_mode, data.boost_solar_only)
            _assign(
                facade,
                data,
                cfg,
                plan_mode=BatteryMode.GRID_CHARGING,
                now=T0 + timedelta(minutes=minute),
            )
            if (data.active_mode, data.boost_solar_only) != before:
                commits.append((data.active_mode, data.boost_solar_only))
        assert commits == [(BatteryMode.GRID_CHARGING, False)]
        assert facade._nudge_holding is True

        # The plan lets go: the nudge resumes.
        cfg.precharge_runway_slack_min = 600.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=200))
        assert data.debug_mode_source == "tesla_hold_nudge"
        assert data.boost_solar_only is True

    def test_planned_grid_boost_wins_a_blind_cycle(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        self._latched(facade, data, cfg)
        cfg.precharge_runway_slack_min = None
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.BOOST_CHARGING,
            now=T0 + timedelta(minutes=145),
        )
        assert data.active_mode == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is False
        assert data.debug_mode_source != "tesla_hold_nudge"

    def test_hold_wait_never_delays_a_planned_top_up_while_blind(self):
        """Solar slack well above the margin, so the wait clause is the one that
        matters: blind arm, planned top-up goes ahead; sighted, it waits."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION  # sighted: waits

        cfg.precharge_runway_slack_min = None
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=25),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING

    def test_a_backstop_during_an_unlatched_wait_uses_the_hold_up(self):
        """Review nit 4: the arm fires while the hold is only being waited out.
        After it lets go the wait does not resume (no fire/release saw-tooth), so
        the plan's top-up goes ahead as on main."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.precharge_runway_slack_min = 14.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=20))
        assert data.debug_mode_source == "runway_backstop"
        assert facade._nudge_spent is True

        cfg.precharge_runway_slack_min = 600.0
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=25),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING

    def test_the_real_slack_none_case_at_target_100(self):
        """The reviewer's repro: at target 100% and SOC 14.9950347567031 the
        planner used to read no boost duration (float residue under 100, #1290);
        it now reads one. An unreadable slack is still a blind arm to the facade,
        not 'nothing to worry about'."""
        from custom_components.localshift.engine.core import DPPlanner

        live = _config(
            min_soc_pct=10.0,
            demand_window_target_soc_pct=100.0,
            charge_taper_start_pct=90.0,
            charge_taper_min_factor=0.2,
        )
        assert DPPlanner._boost_minutes_to_close_gap(live, 14.9950347567031) is not None
        assert (
            OptimizerFacade._runway_slack(_config(precharge_runway_slack_min=None))
            is None
        )
        assert (
            OptimizerFacade._runway_slack(_config(precharge_runway_slack_min=0.0))
            == 0.0
        )

    def test_no_hold_in_a_mode_localshift_commanded(self):
        """In PROACTIVE_EXPORT LocalShift itself told the battery to export."""
        facade = OptimizerFacade()
        data = _data(active_mode=BatteryMode.PROACTIVE_EXPORT)
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is False
        assert facade._tesla_hold.held is False

    def test_planned_charge_before_the_urgency_window_goes_ahead_while_held(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0, urgency_window_start_idx=5)
        _hold_recognised(facade, data, cfg)
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_negative_price_charge_goes_ahead_while_held(self):
        """A charge at a negative import price is a cost decision, not a top-up:
        it is neither held back nor turned solar-only."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        data.mode_decision_allowed = True
        data.general_price = -0.05
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_pre_window_spike_wins_over_a_latched_nudge(self):
        """Major 2 of the second review: the nudge must not force BOOST where main's
        backstops could not. Price above the pre-charge ceiling (a spike): the plan's
        PROACTIVE_EXPORT commits over the latched nudge."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert data.debug_mode_source == "tesla_hold_nudge"

        data.general_price = 4.0  # spike, well over max_precharge_price 0.50
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.PROACTIVE_EXPORT,
            now=T0 + timedelta(minutes=145),
        )
        assert data.active_mode == BatteryMode.PROACTIVE_EXPORT
        assert data.boost_solar_only is False
        assert data.debug_mode_source == "precharge_backstop_release"

    def test_negative_price_planned_charge_wins_over_a_latched_nudge(self):
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert data.boost_solar_only is True

        data.general_price = -0.05
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=145),
        )
        assert data.active_mode == BatteryMode.GRID_CHARGING
        assert data.boost_solar_only is False

    def test_prices_unavailable_does_not_start_a_nudge(self):
        facade = OptimizerFacade()
        data = _data(prices_available=False)
        cfg = _config(solar_topup_slack_min=10.0)
        _hold_recognised(facade, data, cfg)
        assert facade._nudge_holding is False
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION

    def test_waiting_does_not_pin_a_forced_boost(self):
        """Review nit: the hold wait returned before the backstop release, so a
        forced boost could stay pinned while a planned charge waited."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        facade._backstop_holding = True
        data.active_mode = BatteryMode.BOOST_CHARGING
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert facade._backstop_holding is False
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.debug_mode_source == "precharge_backstop_release"

    def test_margin_zero_turns_hold_handling_off(self):
        """precharge_runway_margin_min=0 is the operator's off switch: no wait,
        no nudge, so a planned charge goes ahead as before #1282."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=5.0, precharge_runway_margin_min=0.0)
        _hold_recognised(facade, data, cfg)
        assert data.tesla_hold_active is True
        assert facade._nudge_holding is False
        data.mode_decision_allowed = True
        _assign(
            facade,
            data,
            cfg,
            plan_mode=BatteryMode.GRID_CHARGING,
            now=T0 + timedelta(minutes=20),
        )
        assert data.active_mode != BatteryMode.SELF_CONSUMPTION

    def test_margin_set_to_zero_releases_a_latched_nudge(self):
        """The operator turns the margin to 0 mid-nudge: the latch ends and the
        cycle falls back to main's behaviour, not a solar-only boost."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _hold_recognised(facade, data, cfg)
        cfg.solar_topup_slack_min = 10.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=140))
        assert facade._nudge_holding is True

        cfg.precharge_runway_margin_min = 0.0
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=141))
        assert facade._nudge_holding is False
        assert data.debug_mode_source != "tesla_hold_nudge"
        assert data.active_mode == BatteryMode.SELF_CONSUMPTION
        assert data.boost_solar_only is False

    def test_out_of_lock_gap_does_not_latch_at_once(self):
        """The in-lock path skipped for 20 minutes: the next in-lock observation
        restarts the clock rather than latching on a stale start."""
        facade = OptimizerFacade()
        data = _data()
        cfg = _config(solar_topup_slack_min=150.0)
        _assign(facade, data, cfg, now=T0)
        data.mode_backstop_allowed = False
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=10))
        data.mode_backstop_allowed = True
        _assign(facade, data, cfg, now=T0 + timedelta(minutes=20))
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

    @staticmethod
    def _machine_reading(switch_state: str | None) -> StateMachine:
        """A machine whose controller reads a real grid-charging switch state."""
        entity = DEFAULT_ENTITY_IDS["teslemetry_allow_charging_from_grid"]
        now = datetime.now(UTC)
        states = (
            {}
            if switch_state is None
            else {
                entity: SimpleNamespace(
                    state=switch_state,
                    attributes={},
                    last_updated=now,
                    last_reported=now,
                )
            }
        )
        hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
        controller = BatteryController(
            hass, lambda key: DEFAULT_ENTITY_IDS.get(key, f"entity.{key}")
        )
        return StateMachine(
            controller,
            MagicMock(),
            lambda key: False,
            lambda key, default=None: default,
            MagicMock(),
        )

    @pytest.mark.parametrize(
        ("switch", "solar_only"),
        [
            ("off", True),
            ("on", False),
            ("unavailable", False),
            ("unknown", False),
            (None, False),
        ],
        ids=["off", "on", "unavailable", "unknown", "missing"],
    )
    def test_restart_infers_the_solar_only_flag(self, switch, solar_only):
        """After a restart an inferred BOOST takes the flag from the grid switch:
        off is solar-only, on is grid, and an unreadable switch means grid."""
        data = _data(boost_solar_only=not solar_only)
        data.force_discharge_active = False
        data.boost_charge_active = True

        machine = self._machine_reading(switch)

        assert machine.infer_current_hardware_mode(data) == BatteryMode.BOOST_CHARGING
        assert data.boost_solar_only is solar_only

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
