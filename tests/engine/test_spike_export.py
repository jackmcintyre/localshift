"""Unit tests for the confirmed-spike verdict in engine/spike_export.py."""

from __future__ import annotations

from custom_components.localshift.engine.spike_export import (
    apply_spike_export_admission,
    is_confirmed_spike,
)
from custom_components.localshift.engine.types import OptimizerConfig, SlotContext


def _slots(sell0: float) -> list[SlotContext]:
    """Eight half-hours at a flat 0.20 buy; slot 0 sells at ``sell0``."""
    return [
        SlotContext(
            slot_index=i,
            timestamp_iso=f"2026-10-12T{i:02d}:00:00",
            slot_interval_minutes=30,
            buy_price=0.20,
            sell_price=sell0 if i == 0 else 0.10,
            solar_kwh=0.0,
            consumption_kwh=0.5,
        )
        for i in range(8)
    ]


def test_a_genuine_spike_is_confirmed():
    assert is_confirmed_spike(_slots(10.0), OptimizerConfig()) is True


def test_an_ordinary_price_is_not_a_spike():
    assert is_confirmed_spike(_slots(0.30), OptimizerConfig()) is False


def test_no_slots_is_not_a_spike():
    assert is_confirmed_spike([], OptimizerConfig()) is False


def test_the_verdict_ignores_the_kill_switch():
    config = OptimizerConfig(spike_export_enabled=False)
    assert is_confirmed_spike(_slots(10.0), config) is True


def test_admission_follows_the_kill_switch_but_matches_the_verdict():
    on = OptimizerConfig(spike_export_enabled=True)
    slots = _slots(10.0)
    apply_spike_export_admission(slots, on)
    assert slots[0].spike_export_admitted is True
    assert on.spike_export_now["admitted"] is True

    off = OptimizerConfig(spike_export_enabled=False)
    slots = _slots(10.0)
    apply_spike_export_admission(slots, off)
    assert slots[0].spike_export_admitted is False
    assert off.spike_export_now["admitted"] is False
