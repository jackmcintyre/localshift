"""#1389: the grid-charging switch is a required entity.

A missing, disabled or renamed switch is one configuration problem in entity
health, and automation holds, the same as for the other required battery
entities. A brief unavailable blocks only while it lasts and clears on recovery.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.localshift.utils.entity_configs import (
    CONTROL_ENTITY_KEYS,
    ENTITY_CONFIG,
    EntityCategory,
)
from custom_components.localshift.utils.validation import (
    EntityStatus,
    EntityValidator,
    IntegrationStatus,
)

SWITCH_KEY = "teslemetry_allow_charging_from_grid"
IDS = {
    "teslemetry_soc": "sensor.site_soc",
    "teslemetry_operation_mode": "select.site_operation_mode",
    "teslemetry_backup_reserve": "number.site_backup_reserve",
    "teslemetry_allow_export": "select.site_allow_export",
    SWITCH_KEY: "switch.site_allow_charging_from_grid",
    "pricing_general_price": "sensor.general_price",
    "pricing_feed_in_price": "sensor.feed_in_price",
}
HEALTHY = {
    "sensor.site_soc": "50",
    "select.site_operation_mode": "autonomous",
    "number.site_backup_reserve": "50",
    "select.site_allow_export": "pv_only",
    "switch.site_allow_charging_from_grid": "off",
    "sensor.general_price": "0.20",
    "sensor.feed_in_price": "0.05",
}


def _validator(states: dict[str, str]) -> EntityValidator:
    hass = MagicMock()

    def get(entity_id):
        if entity_id not in states:
            return None
        now = datetime.now(UTC)
        return SimpleNamespace(
            state=states[entity_id], attributes={}, last_updated=now, last_reported=now
        )

    hass.states.get = get
    validator = EntityValidator(hass, IDS.get)
    validator.check_all_entities()
    return validator


def test_the_switch_is_required():
    assert ENTITY_CONFIG[SWITCH_KEY]["category"] is EntityCategory.REQUIRED


def test_the_switch_is_not_a_control_entity_for_the_readiness_fallback():
    """The fallback write is judged by the same three entities as before."""
    assert SWITCH_KEY not in CONTROL_ENTITY_KEYS


@pytest.mark.parametrize("state", ["on", "off"])
def test_a_readable_switch_is_healthy(state):
    validator = _validator({**HEALTHY, "switch.site_allow_charging_from_grid": state})

    assert validator.should_allow_automation(log=False)
    assert validator.status is not IntegrationStatus.ERROR
    assert validator.get_required_entities_status()[SWITCH_KEY] is True


def test_a_missing_switch_is_one_configuration_error_and_holds_automation():
    states = {k: v for k, v in HEALTHY.items() if "allow_charging" not in k}
    validator = _validator(states)

    assert validator._entity_health[SWITCH_KEY].status is EntityStatus.MISSING
    assert not validator.should_allow_automation(log=False)
    assert validator.status is IntegrationStatus.ERROR
    assert validator.errors == ["Allow charging from grid switch: entity not found"]


def test_a_briefly_unavailable_switch_blocks_only_while_it_lasts():
    states = {**HEALTHY, "switch.site_allow_charging_from_grid": "unavailable"}
    validator = _validator(states)

    assert validator._entity_health[SWITCH_KEY].status is EntityStatus.UNAVAILABLE
    assert not validator.should_allow_automation(log=False)

    states["switch.site_allow_charging_from_grid"] = "on"
    validator.check_all_entities()

    assert validator._entity_health[SWITCH_KEY].consecutive_failures == 0
    assert validator.should_allow_automation(log=False)
    assert validator.status is not IntegrationStatus.ERROR


@pytest.mark.parametrize(
    "other", ["select.site_operation_mode", "number.site_backup_reserve"]
)
def test_the_switch_is_treated_like_the_other_required_battery_entities(other):
    """An unavailable switch and an unavailable operation mode hold automation alike."""
    switch_down = _validator({
        **HEALTHY,
        "switch.site_allow_charging_from_grid": "unavailable",
    })
    other_down = _validator({**HEALTHY, other: "unavailable"})

    assert switch_down.should_allow_automation(log=False) is False
    assert other_down.should_allow_automation(log=False) is False
    assert switch_down.status is other_down.status is IntegrationStatus.ERROR


def test_the_control_only_check_ignores_the_switch():
    """The readiness-fallback write is not newly blocked by a missing switch."""
    states = {k: v for k, v in HEALTHY.items() if "allow_charging" not in k}
    validator = _validator(states)

    assert validator.should_allow_control_writes(log=False)


def test_an_unknown_switch_does_not_hold_automation():
    """Unknown is reported as an error (#1313) but does not hold automation at once."""
    validator = _validator({
        **HEALTHY,
        "switch.site_allow_charging_from_grid": "unknown",
    })

    assert validator._entity_health[SWITCH_KEY].status is EntityStatus.UNKNOWN
    assert validator.should_allow_automation(log=False)
    assert validator.status is IntegrationStatus.ERROR
