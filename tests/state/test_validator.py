"""#1315: the validator never reads an unreadable grid-charging switch as "off"."""

import pytest

from custom_components.localshift.state.validator import TransitionValidator
from tests.integration.test_unavailable_entity_writes import (
    EXPORT_MODE,
    GRID_SWITCH,
    OPERATION_MODE,
    RESERVE,
    _Hass,
    _ids,
    _state,
)


@pytest.mark.parametrize("value", ["unavailable", "unknown", None])
async def test_verify_fails_when_the_grid_charging_switch_is_unreadable(value):
    states = {
        OPERATION_MODE: _state("self_consumption"),
        RESERVE: _state("10"),
        EXPORT_MODE: _state("pv_only"),
    }
    if value is not None:
        states[GRID_SWITCH] = _state(value)
    validator = TransitionValidator(_Hass(states), _ids)
    assert (
        await validator.verify_current_state(
            expected_operation_mode="self_consumption",
            expected_backup_reserve=10,
            expected_export_mode="pv_only",
            expected_grid_charging_allowed=False,
        )
        is False
    )


async def test_verify_passes_when_the_grid_charging_switch_reads_off():
    validator = TransitionValidator(
        _Hass({
            OPERATION_MODE: _state("self_consumption"),
            RESERVE: _state("10"),
            EXPORT_MODE: _state("pv_only"),
            GRID_SWITCH: _state("off"),
        }),
        _ids,
    )
    assert await validator.verify_current_state(
        expected_operation_mode="self_consumption",
        expected_backup_reserve=10,
        expected_export_mode="pv_only",
        expected_grid_charging_allowed=False,
    )


async def test_transition_validation_fails_when_the_grid_charging_switch_is_unreadable():
    validator = TransitionValidator(
        _Hass({
            OPERATION_MODE: _state("self_consumption"),
            RESERVE: _state("10"),
            EXPORT_MODE: _state("pv_only"),
            GRID_SWITCH: _state("unavailable"),
        }),
        _ids,
    )
    assert (
        await validator.validate_transition(
            expected_operation_mode="self_consumption",
            expected_backup_reserve=10,
            expected_export_mode="pv_only",
            expected_grid_charging_allowed=False,
            timeout=2,
        )
        is False
    )
