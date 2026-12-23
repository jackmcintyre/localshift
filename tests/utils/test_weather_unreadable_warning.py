"""#1408: a weather feed that stays down shows in integration status.

Driven through EntityMonitor with the real validator and data, the path the
status sensor reads.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.localshift.const import (
    CONF_TESLEMETRY_STORM_WATCH,
    CONF_WEATHER_ENTITY,
    DEFAULT_ENTITY_IDS,
)
from custom_components.localshift.coordinator.data import CoordinatorData
from custom_components.localshift.coordinator.entity_monitor import EntityMonitor
from custom_components.localshift.state.reader import StateReader
from custom_components.localshift.utils.validation import EntityValidator

WEATHER = "weather.example"
START = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)


class Feed:
    """A monitor over a house where only the weather entity can be broken."""

    def __init__(self, configured: str = WEATHER):
        self.configured = configured
        self.weather: str | None = "sunny"
        hass = SimpleNamespace(states=SimpleNamespace(get=self._state))
        self.validator = EntityValidator(
            hass,
            lambda key: (
                self.configured
                if key == CONF_WEATHER_ENTITY
                else DEFAULT_ENTITY_IDS.get(key, "")
            ),
        )
        # Only the weather entity is under test: the rest stay healthy.
        self.validator._entity_config = {
            CONF_WEATHER_ENTITY: self.validator._entity_config[CONF_WEATHER_ENTITY]
        }
        self.validator._entity_health = {
            CONF_WEATHER_ENTITY: self.validator._entity_health[CONF_WEATHER_ENTITY]
        }
        self.validator.check_all_localshift_entities = lambda: {}
        self.validator.check_orphaned_owned_entities = lambda _entry_id: {}
        coordinator = MagicMock()
        coordinator._entity_validator = self.validator
        coordinator._is_in_startup_grace.return_value = False
        coordinator.data = CoordinatorData()
        self.data = coordinator.data
        self.monitor = EntityMonitor(coordinator)

    def _state(self, entity_id):
        if self.weather is None:
            return None
        now = dt_util.now()
        return SimpleNamespace(
            state=self.weather, attributes={}, last_updated=now, last_reported=now
        )

    def check(self, hours: float) -> str:
        at = START + timedelta(hours=hours)
        with (
            patch.object(dt_util, "utcnow", return_value=at),
            patch.object(dt_util, "now", return_value=at),
        ):
            self.monitor.check_entity_health()
        return self.data.integration_status


@pytest.mark.parametrize("broken", ["unavailable", "unknown", None])
def test_a_weather_feed_down_for_six_hours_degrades_the_status(broken):
    feed = Feed()
    feed.weather = broken

    assert feed.check(0) == "ok"
    assert feed.check(5.9) == "ok"
    assert feed.check(6) == "degraded"
    assert "may be missing their weather adjustment" in feed.data.entity_warnings[0]
    assert feed.data.entity_errors == []
    assert feed.validator.should_allow_automation() is True
    assert feed.validator.should_allow_control_writes() is True


def test_any_readable_value_clears_it_and_restarts_the_clock():
    feed = Feed()
    feed.weather = "unavailable"
    feed.check(0)
    assert feed.check(7) == "degraded"

    feed.weather = "cloudy"
    assert feed.check(7.1) == "ok"

    feed.weather = "unavailable"
    assert feed.check(8) == "ok"
    assert feed.check(13.9) == "ok"
    assert feed.check(14) == "degraded"


def test_no_weather_entity_configured_never_warns():
    feed = Feed(configured="")
    feed.weather = None

    feed.check(0)
    assert feed.check(48) == "ok"


def test_changing_the_weather_entity_restarts_the_clock():
    feed = Feed()
    feed.weather = "unavailable"
    feed.check(0)
    assert feed.check(7) == "degraded"

    feed.configured = "weather.other"
    feed.monitor.reset_entity_tracking_on_options_change()
    assert feed.check(7.1) == "ok"
    assert feed.check(13.2) == "degraded"

    feed.configured = ""
    feed.check(14)
    feed.configured = WEATHER
    assert feed.check(26) == "ok"


def test_a_check_before_the_reset_still_sees_the_change():
    feed = Feed()
    feed.weather = "unavailable"
    feed.check(0)
    assert feed.check(7) == "degraded"

    feed.configured = "weather.other"
    assert feed.check(7.1) == "ok"
    feed.monitor.reset_entity_tracking_on_options_change()
    assert feed.check(13.2) == "degraded"


def test_an_unrelated_option_write_keeps_the_warning():
    feed = Feed()
    feed.weather = "unavailable"
    feed.check(0)
    assert feed.check(7) == "degraded"

    feed.monitor.reset_entity_tracking_on_options_change()

    assert feed.check(7.1) == "degraded"


def test_only_the_weather_entity_warns_for_being_down():
    feed = Feed()
    key = CONF_TESLEMETRY_STORM_WATCH
    source = EntityValidator(MagicMock(), lambda k: DEFAULT_ENTITY_IDS.get(k, ""))
    feed.validator._entity_config[key] = source._entity_config[key]
    feed.validator._entity_health[key] = source._entity_health[key]
    states = feed.validator.hass.states.get
    feed.validator.hass.states.get = lambda entity_id: (
        states(entity_id) if entity_id == WEATHER else None
    )

    feed.check(0)
    assert feed.check(12) == "ok"
    assert feed.data.entity_warnings == []


# What the warning is allowed to change: reporting fields only.
REPORTING_FIELDS = {
    "integration_status",
    "integration_status_message",
    "entity_warnings",
    "entity_health",
    "last_entity_check",
}


def test_the_warning_changes_nothing_but_the_reporting_fields():
    feed = Feed()
    feed.weather = "unavailable"
    reader = StateReader.__new__(StateReader)
    feed.data.soc = 50.0
    feed.data.soc_available = True
    feed.data.prices_available = True
    feed.data.operation_mode = "self_consumption"
    feed.data.backup_reserve = 10
    feed.data.forecast_ready = True
    feed.check(0)
    feed.check(5.9)
    ready_before = reader.check_automation_ready(feed.data)
    before = asdict(feed.data)

    feed.check(6)
    ready_after = reader.check_automation_ready(feed.data)
    after = asdict(feed.data)

    changed = {name for name in after if after[name] != before[name]}
    assert "integration_status" in changed
    assert changed <= REPORTING_FIELDS
    assert ready_before[0] is True
    assert ready_after[0] is True
