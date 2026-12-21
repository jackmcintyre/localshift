"""Guard (#1371): no LocalShift sensor's recorded attributes may pass HA's limit.

The recorder drops ALL of an entity's attributes when the JSON it would store
is over 16,384 bytes, and it measures after removing ``_unrecorded_attributes``.
So a sensor may publish a large live attribute (the optimizer plan lists are
16 KB and 34 KB live) as long as that attribute is unrecorded. This runs a real
48-slot plan through every sensor and HA's own recorder filter, and fails if
one would go over, or if a sensor can no longer be measured.
"""

import importlib
import inspect
import json
import logging
import pkgutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.recorder.const import ALL_DOMAIN_EXCLUDE_ATTRS
from homeassistant.components.recorder.db_schema import (
    MAX_STATE_ATTRS_BYTES,
    StateAttributes,
)
from homeassistant.core import State

import custom_components.localshift.sensors as sensors_pkg
from custom_components.localshift.sensors.base import LocalShiftSensorBase
from scripts import replay_plan_baseline as rpb

SCENARIO = Path(__file__).parents[2] / "simulations" / "scenarios" / "sunny-day.json"
# Sensors with no plan-sized data that cannot be built without their own setup.
UNMEASURED = {"BuildSensor": "a static build stamp read from disk"}
# The limit is a hard cliff (everything is dropped), so keep clear of it.
MARGIN_BYTES = 4096


@pytest.fixture(scope="module")
def plan_data():
    """CoordinatorData after a real live-like planning cycle."""
    captured = {}
    original = rpb._record

    def _record(data):
        captured["data"] = data
        return original(data)

    rpb._record = _record
    try:
        rpb.replay(json.loads(SCENARIO.read_text()), rpb.LIVE_LIKE)
    finally:
        rpb._record = original
    logging.disable(logging.NOTSET)
    return _fill_histories(captured["data"])


def _fill_histories(data):
    """Run the rolling histories to their real caps, as a long-running house has.

    One replay cycle leaves them nearly empty (2 B), which would let a history
    attribute become recorded unnoticed. Shapes and caps match the writers:
    decision_lag_history 50 (state/machine.py), boundary_lag_history 200 per
    grant source over several sources, forecast_history 200
    (forecast/history_store.py), decision_log 50.
    """
    stamp = "2026-02-16T10:00:00+11:00"
    data.decision_lag_history = [
        {
            "from_mode": "self_consumption",
            "to_mode": "charge_grid",
            "command_lag": 1.23,
            "physical_lag": 4.56,
            "decision_time": stamp,
            "command_time": stamp,
            "observable": True,
            "timed_out": False,
        }
        for _ in range(50)
    ]
    entry = {
        "from_mode": "self_consumption",
        "to_mode": "charge_grid",
        "boundary_lag": 12.34,
        "grant_source": "",
        "interval_start_utc": "2026-02-15T23:00:00+00:00",
        "transition_time": stamp,
    }
    data.boundary_lag_history = {
        source: [{**entry, "grant_source": source} for _ in range(200)]
        for source in ("price", "plan", "backstop", "manual", "unknown")
    }
    data.forecast_history = [
        {
            "prediction_time": stamp,
            "target_time": stamp,
            "offset_minutes": 60,
            "predicted_soc": 55.5,
            "predicted_buy_price": 0.2543,
            "predicted_sell_price": 0.0521,
        }
        for _ in range(200)
    ]
    data.decision_log = [
        {
            "timestamp": stamp,
            "old_mode": "self_consumption",
            "new_mode": "charge_grid",
            "old_mode_display": "Self consumption",
            "new_mode_display": "Charge from grid",
            "buy_price": 0.25,
            "sell_price": 0.05,
            "soc": 55,
            "effective_threshold": 0.2,
            "reason": "Cheap import window, charging towards the target",
        }
        for _ in range(50)
    ]
    return data


def _sensor_classes() -> list[type[LocalShiftSensorBase]]:
    classes = []
    for module_info in pkgutil.iter_modules(sensors_pkg.__path__):
        module = importlib.import_module(f"{sensors_pkg.__name__}.{module_info.name}")
        classes.extend(
            cls
            for _, cls in inspect.getmembers(module, inspect.isclass)
            if cls.__module__ == module.__name__
            and issubclass(cls, LocalShiftSensorBase)
            and cls is not LocalShiftSensorBase
        )
    return classes


def _recorded_bytes(cls, attributes: dict) -> int:
    """What HA's recorder would store, through its own filter.

    The recorder answers ``{}`` both when every attribute is unrecorded and when
    it dropped them for size, so tell the two apart by whether anything was left
    to store.
    """
    unrecorded = cls._Entity__combined_unrecorded_attributes
    state = State(
        "sensor.test", "x", attributes, state_info={"unrecorded_attributes": unrecorded}
    )
    event = SimpleNamespace(data={"new_state": state})
    stored = StateAttributes.shared_attrs_bytes_from_event(event, None)
    left = {
        k: v
        for k, v in attributes.items()
        if k not in ALL_DOMAIN_EXCLUDE_ATTRS and k not in unrecorded
    }
    if stored == b"{}" and left:
        return MAX_STATE_ATTRS_BYTES + 1  # dropped for size
    return len(stored)


def test_the_plan_is_a_full_horizon(plan_data) -> None:
    assert len(plan_data.optimizer_decisions) >= 48


def test_every_sensors_recorded_attributes_stay_under_the_limit(plan_data) -> None:
    unmeasured, too_big = [], []
    for cls in _sensor_classes():
        if cls.__name__ in UNMEASURED:
            continue
        sensor = cls.__new__(cls)
        sensor.coordinator = MagicMock()
        sensor.coordinator.data = plan_data
        try:
            attributes = sensor.extra_state_attributes
        except Exception as err:  # noqa: BLE001 - reported below, not swallowed
            unmeasured.append(f"{cls.__name__}: {err!r}")
            continue
        if not attributes:
            continue
        size = _recorded_bytes(cls, dict(attributes))
        if size > MAX_STATE_ATTRS_BYTES - MARGIN_BYTES:
            too_big.append(f"{cls.__name__}: {size} B")
    assert not unmeasured, f"could not measure: {unmeasured}"
    assert not too_big, f"recorded attributes near/over the limit: {too_big}"


def test_the_histories_are_full(plan_data) -> None:
    assert len(plan_data.decision_lag_history) == 50
    assert len(plan_data.forecast_history) == 200
    assert len(plan_data.decision_log) == 50


def test_the_two_plan_lists_are_big_live_and_small_recorded(plan_data) -> None:
    """The reason the guard matters: live size is over the limit by design."""
    from custom_components.localshift.sensors.forecast import OptimizerPlanSensor
    from custom_components.localshift.sensors.optimizer import (
        OptimizerPlanDetailedSensor,
    )

    for cls in (OptimizerPlanSensor, OptimizerPlanDetailedSensor):
        sensor = cls.__new__(cls)
        sensor.coordinator = MagicMock()
        sensor.coordinator.data = plan_data
        attributes = sensor.extra_state_attributes
        live = len(json.dumps(attributes, default=str))
        assert live > MAX_STATE_ATTRS_BYTES * 0.9, cls.__name__
        assert _recorded_bytes(cls, dict(attributes)) < 1024, cls.__name__


def test_the_rolling_histories_stay_unrecorded(plan_data) -> None:
    """The rings are 3-5 KB each, so a size check cannot see them going recorded.

    They are unrecorded for churn, not size (#945, #1283): each rewrites a new
    state_attributes row on every change. Pin that, so recording one fails here.
    """
    from custom_components.localshift.sensors.forecast import (
        DecisionLogSensor,
        ForecastHistorySensor,
    )
    from custom_components.localshift.sensors.status import DecisionLagSensor

    expected = {
        DecisionLagSensor: {"history", "boundary_lag_history"},
        DecisionLogSensor: {"history"},
        ForecastHistorySensor: {"history"},
    }
    for cls, attrs in expected.items():
        assert attrs <= cls._Entity__combined_unrecorded_attributes, cls.__name__
