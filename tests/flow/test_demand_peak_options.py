"""Demand peak settings in the options flow (issue #1419)."""

from unittest.mock import MagicMock, patch

import pytest
import voluptuous as vol

from custom_components.localshift.const import (
    CONF_BILLING_RESET_DAY,
    CONF_DEMAND_RATE,
    CONF_GRID_IMPORT_METER,
    CONF_NOTIFY_SERVICE,
)
from custom_components.localshift.flow import LocalShiftOptionsFlow

STORED = {CONF_GRID_IMPORT_METER: "sensor.test_import", CONF_DEMAND_RATE: 12.5}


def make_flow(options):
    entry = MagicMock()
    entry.data = {}
    entry.options = options
    flow = LocalShiftOptionsFlow()
    flow.hass = MagicMock()
    flow.async_create_entry = lambda data: {"type": "create_entry", "data": data}
    return flow, entry


def fields(schema):
    return {str(marker): marker for marker in schema.schema}


def test_meter_and_rate_have_no_default_and_the_reset_day_is_the_first():
    flow = LocalShiftOptionsFlow()
    found = fields(flow._build_settings_schema({}, [], []))

    for key in (CONF_GRID_IMPORT_METER, CONF_DEMAND_RATE):
        assert found[key].default is vol.UNDEFINED
        assert found[key].description is None
    assert found[CONF_BILLING_RESET_DAY].default() == 1


def test_stored_values_are_offered_back():
    flow = LocalShiftOptionsFlow()
    found = fields(flow._build_settings_schema(STORED, [], []))

    for key, value in STORED.items():
        assert found[key].description == {"suggested_value": value}


@pytest.mark.parametrize(
    ("submitted", "expected"),
    [
        (STORED, STORED),
        ({}, {}),  # cleared fields are removed, not kept from before
    ],
)
async def test_saving_and_clearing(submitted, expected):
    flow, entry = make_flow({**STORED, "kept": 1})

    async def fine(*_args):
        return None

    # Patched where the step looks them up, whatever other tests have imported.
    names = (
        "validate_notify_service",
        "validate_away_entity",
        "get_notify_services",
        "get_weather_entities",
    )
    with (
        patch.object(LocalShiftOptionsFlow, "config_entry", entry, create=True),
        patch.dict(
            LocalShiftOptionsFlow.async_step_settings.__globals__,
            dict.fromkeys(names, fine),
        ),
    ):
        result = await flow.async_step_settings({CONF_NOTIFY_SERVICE: "", **submitted})

    assert "data" in result, result
    saved = result["data"]
    assert saved["kept"] == 1
    for key in STORED:
        assert saved.get(key) == expected.get(key)
