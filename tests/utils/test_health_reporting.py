"""Entity health reports what the planner actually reads.

#1313: unknown on a required entity is an error, like unavailable.
#1316: the health check watches the same weather entity as the reader.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.localshift.const import (
    CONF_WEATHER_ENTITY,
    DEFAULT_ENTITY_IDS,
)
from custom_components.localshift.coordinator.coordinator import (
    LocalShiftCoordinator,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.state.reader import StateReader
from custom_components.localshift.utils.validation import (
    EntityValidator,
    IntegrationStatus,
)


def _state(value):
    now = datetime.now(UTC)
    return SimpleNamespace(
        state=value, attributes={}, last_updated=now, last_reported=now
    )


@pytest.mark.parametrize("key", ["teslemetry_soc", "teslemetry_operation_mode"])
def test_an_unknown_required_entity_is_an_error(key):
    states = {DEFAULT_ENTITY_IDS[key]: _state("unknown")}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    validator = EntityValidator(hass, lambda k: DEFAULT_ENTITY_IDS.get(k, ""))
    validator.check_entity(key)
    validator._update_cached_status()

    assert validator.status is IntegrationStatus.ERROR
    assert any("unknown state" in error for error in validator.errors)


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        (
            {CONF_WEATHER_ENTITY: "weather.a"},
            {CONF_WEATHER_ENTITY: "weather.b"},
            "weather.b",
        ),
        ({CONF_WEATHER_ENTITY: "weather.a"}, {}, "weather.a"),
        ({CONF_WEATHER_ENTITY: "weather.a"}, {CONF_WEATHER_ENTITY: ""}, "weather.a"),
        ({}, {}, ""),
    ],
)
def test_the_health_check_watches_the_weather_entity_the_reader_uses(
    data, options, expected
):
    entry = SimpleNamespace(data=data, options=options)
    coordinator = LocalShiftCoordinator.__new__(LocalShiftCoordinator)
    coordinator.entry = entry
    reader = StateReader.__new__(StateReader)
    reader.hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: None))
    reader.entry = entry
    read = CoordinatorData()
    reader._read_weather_state(read)

    assert coordinator.get_entity_id(CONF_WEATHER_ENTITY) == expected
    assert read.weather_entity_id == expected
