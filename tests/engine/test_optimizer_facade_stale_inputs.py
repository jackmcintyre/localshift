"""#1276: the optimizer summary says when the plan rests on frozen inputs."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.engine.optimizer_facade import OptimizerFacade
from custom_components.localshift.engine.types import OptimizerResult


def _summary(entity_health: dict[str, Any]) -> dict[str, Any]:
    data = CoordinatorData()
    data.entity_health = entity_health
    OptimizerFacade()._write_optimizer_fields(
        data,
        OptimizerResult(success=True),
        SimpleNamespace(to_parity_dict=lambda: {}, horizon_hours=24, all_solcast=[]),
        {},
        "cycle-1",
        None,
        None,
    )
    return data.optimizer_summary


def test_frozen_battery_inputs_mark_the_summary_degraded() -> None:
    summary = _summary({
        "teslemetry_soc": {"status": "stale"},
        "teslemetry_solar_power": {"status": "stale"},
        "teslemetry_battery_power": {"status": "ok"},
        "teslemetry_backup_reserve": {"status": "stale"},
    })

    assert summary["success"] is True
    assert summary["degraded"] is True
    assert summary["stale_inputs"] == ["teslemetry_soc", "teslemetry_solar_power"]


def test_fresh_inputs_leave_the_summary_clean() -> None:
    summary = _summary({"teslemetry_soc": {"status": "ok"}})

    assert "degraded" not in summary
    assert "stale_inputs" not in summary


def test_stale_input_outside_the_battery_set_is_not_listed() -> None:
    summary = _summary({"pricing_general_price": {"status": "stale"}})

    assert "degraded" not in summary
