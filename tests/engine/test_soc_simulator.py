"""SocSimulator._simulate_with_additional_load: missed target at any price (#1278).

The simulator flagged a missed window-entry target only when a cheap slot
existed to grid charge in. On a dear afternoon every added load passed, which
is how the load-shift signal came to call +5 kW "safe" with 0.44 kW of surplus.
``require_target`` counts any miss as a failure.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest

from custom_components.localshift.engine.soc_simulator import SocSimulator

NOW = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)


def _solcast(kw: float) -> list[dict]:
    day = NOW.replace(hour=0)
    return [
        {
            "period_start": (day + timedelta(minutes=30 * i)).isoformat(),
            "pv_estimate": kw if 18 <= i < 34 else 0.0,
        }
        for i in range(48)
    ]


def _prices(per_kwh: float) -> list[dict]:
    day = NOW.replace(hour=0)
    return [
        {
            "start_time": (day + timedelta(minutes=30 * i)).isoformat(),
            "duration": 30,
            "per_kwh": per_kwh,
        }
        for i in range(48)
    ]


def _fails(
    soc: float, additional_kw: float, price: float, require_target: bool
) -> bool:
    simulator = SocSimulator(lambda *a, **k: (1.0, "stub"))
    return simulator._simulate_with_additional_load(
        base_slot=NOW,
        all_solcast=_solcast(2.5),
        historical_avg_kw={},
        current_load_kw=1.0,
        recent_load_kw=1.0,
        current_soc=soc,
        target_pct=100,
        dw_start_time=time(15, 0),
        effective_cheap_price=0.10,
        general_forecast=_prices(price),
        additional_load_kw=additional_kw,
        require_target=require_target,
    )


class TestRequireTarget:
    def test_dear_afternoon_miss_passed_without_it(self):
        """The old mechanism: no cheap slot, so a missed target passes."""
        assert _fails(80.0, 1.5, price=0.45, require_target=False) is False

    def test_dear_afternoon_miss_fails_with_it(self):
        assert _fails(80.0, 1.5, price=0.45, require_target=True) is True

    @pytest.mark.parametrize("price", [0.05, 0.45])
    def test_reaching_the_target_passes_at_any_price(self, price):
        """80% plus 2 h of 1.5 kW net reaches 100% with nothing added."""
        assert _fails(80.0, 0.0, price=price, require_target=True) is False

    def test_cheap_slot_miss_fails_either_way(self):
        assert _fails(80.0, 1.5, price=0.05, require_target=False) is True
        assert _fails(80.0, 1.5, price=0.05, require_target=True) is True
