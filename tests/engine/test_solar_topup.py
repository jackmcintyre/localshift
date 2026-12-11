"""Issue #1282: how long a solar-only top-up can still wait."""

from __future__ import annotations

from custom_components.localshift.engine.solar_topup import solar_topup_slack_min
from tests.engine.test_tesla_hold_1282 import _config, _slots


class TestSolarTopupSlack:
    def test_ample_surplus_leaves_slack(self):
        # 22 points of 13.5 kWh at ~4.5 kW surplus, taper included, is well under
        # the 240 minutes left: lots of time to wait.
        slack = solar_topup_slack_min(
            _slots(4.5, 240), _config(), terminal_penalty_idx=48, initial_soc_pct=78.0
        )
        assert slack is not None
        assert 120.0 < slack < 235.0

    def test_slack_shrinks_as_the_window_nears(self):
        far = solar_topup_slack_min(_slots(4.5, 240), _config(), 48, 78.0)
        near = solar_topup_slack_min(_slots(4.5, 120), _config(), 24, 78.0)
        assert far is not None and near is not None
        assert near < far

    def test_surplus_too_small_is_none(self):
        # 0.3 kW for an hour is ~0.3 kWh, nowhere near 3 kWh.
        assert solar_topup_slack_min(_slots(0.3, 60), _config(), 12, 78.0) is None

    def test_no_demand_window_is_none(self):
        assert solar_topup_slack_min(_slots(4.5, 60), _config(), None, 78.0) is None

    def test_degenerate_battery_is_none(self):
        cfg = _config(battery_capacity_kwh=0.0)
        assert solar_topup_slack_min(_slots(4.5, 60), cfg, 12, 78.0) is None

    def test_at_target_is_the_whole_runway(self):
        # Slot 0 is not counted: 60 minutes of slots minus the 5-minute slot 0.
        assert solar_topup_slack_min(_slots(4.5, 60), _config(), 12, 100.0) == 55.0

    def test_zero_width_slot_is_skipped(self):
        slots = _slots(4.5, 240)
        slots[3].slot_interval_minutes = 0
        assert solar_topup_slack_min(slots, _config(), 48, 78.0) is not None

    def test_surplus_is_discounted_by_forecast_accuracy(self):
        # Like the #1266 DW-entry gate: charge decisions trust only
        # solar_forecast_accuracy of the forecast, so less slack is left.
        full = solar_topup_slack_min(_slots(4.5, 240), _config(), 48, 78.0)
        discounted = solar_topup_slack_min(
            _slots(4.5, 240), _config(solar_forecast_accuracy=0.7), 48, 78.0
        )
        assert full is not None and discounted is not None
        assert discounted < full

    def test_discount_can_make_solar_fall_short(self):
        # ~4.5 kW for 115 min reaches target raw, not at half the forecast.
        assert solar_topup_slack_min(_slots(4.5, 120), _config(), 24, 78.0) is not None
        cfg = _config(solar_forecast_accuracy=0.5)
        assert solar_topup_slack_min(_slots(4.5, 120), cfg, 24, 78.0) is None

    def test_accuracy_above_one_is_clamped(self):
        cfg = _config(solar_forecast_accuracy=1.5)
        assert solar_topup_slack_min(
            _slots(4.5, 240), cfg, 48, 78.0
        ) == solar_topup_slack_min(_slots(4.5, 240), _config(), 48, 78.0)

    def test_unparseable_timestamp_is_none(self):
        slots = _slots(4.5, 60)
        slots[12].timestamp_iso = "not-a-time"
        assert solar_topup_slack_min(slots, _config(), 12, 78.0) is None
