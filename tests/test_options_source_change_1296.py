"""Issue #1296: changing the pricing source reloads the entry (no restart)."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import State
from homeassistant.util import dt as dt_util

from custom_components.localshift import _async_options_updated
from custom_components.localshift.const import (
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    PRICING_SOURCE_AMBER,
    PRICING_SOURCE_AMBER_EXPRESS,
)
from custom_components.localshift.coordinator import LocalShiftCoordinator

SUB = "custom_components.localshift.services.subscription_manager"
EXPRESS_BUY = "sensor.amber_express_site_general_price"
EXPRESS_SELL = "sensor.amber_express_site_feed_in_price"


@pytest.fixture
def hass():
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states = MagicMock()
    hass.async_create_task = MagicMock(
        side_effect=lambda coro, name=None: (
            coro.close() if hasattr(coro, "close") else None
        )
    )
    return hass


def _forecast() -> list[dict]:
    start = dt_util.now().replace(second=0, microsecond=0)
    return [
        {
            "start_time": (start + timedelta(minutes=5 * i)).isoformat(),
            "end_time": (start + timedelta(minutes=5 * i + 5)).isoformat(),
            "duration": 5,
            "per_kwh": 0.20 + 0.01 * i,
            "demand_window": False,
        }
        for i in range(12)
    ]


async def _start(coordinator) -> None:
    with (
        patch(f"{SUB}.async_track_state_change_event", return_value=MagicMock()),
        patch(f"{SUB}.async_track_time_interval", return_value=MagicMock()),
        patch(f"{SUB}.async_track_time_change", return_value=MagicMock()),
    ):
        await coordinator.async_start()


def _switch_to_express(entry) -> None:
    """What the options flow writes: the source, then the cleared mappings."""
    entry.data = {
        **entry.data,
        CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
        CONF_PRICING_GENERAL_PRICE: EXPRESS_BUY,
        CONF_PRICING_FEED_IN_PRICE: EXPRESS_SELL,
        CONF_PRICING_GENERAL_FORECAST: "",
        CONF_PRICING_FEED_IN_FORECAST: "",
    }


@pytest.mark.usefixtures("mock_storage")
async def test_source_change_reloads_and_the_reloaded_entry_has_a_forecast(
    hass, mock_entry, mock_recorder
) -> None:
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER
    coordinator = LocalShiftCoordinator(hass, mock_entry)
    mock_entry.runtime_data = coordinator
    coordinator.async_recompute_and_evaluate = AsyncMock()
    await _start(coordinator)

    _switch_to_express(mock_entry)
    await _async_options_updated(hass, mock_entry)

    # The listener asks for a reload instead of half-applying the change.
    hass.config_entries.async_schedule_reload.assert_called_once_with(
        mock_entry.entry_id
    )
    coordinator.async_recompute_and_evaluate.assert_not_awaited()

    # The reload builds a new coordinator from the new data: it parses the new
    # source, and the planner has slots to work with.
    states = {
        EXPRESS_BUY: State(EXPRESS_BUY, "0.25", {"detailedForecast": _forecast()}),
        EXPRESS_SELL: State(EXPRESS_SELL, "0.05", {"detailedForecast": _forecast()}),
    }
    hass.states.get = MagicMock(side_effect=states.get)
    reloaded = LocalShiftCoordinator(hass, mock_entry)
    await _start(reloaded)
    reloaded._read_all_external_state()
    assert reloaded._state_reader.pricing_provider.name == "amber_express"
    assert reloaded.data.general_price == pytest.approx(0.25)
    assert len(reloaded.data.general_forecast) > 0


@pytest.mark.usefixtures("mock_storage")
async def test_option_only_changes_still_just_recompute(
    hass, mock_entry, mock_recorder
) -> None:
    coordinator = LocalShiftCoordinator(hass, mock_entry)
    mock_entry.runtime_data = coordinator
    coordinator.async_recompute_and_evaluate = AsyncMock()
    await _start(coordinator)

    mock_entry.options = {**mock_entry.options, "battery_target": 80}
    await _async_options_updated(hass, mock_entry)

    hass.config_entries.async_schedule_reload.assert_not_called()
    coordinator.async_recompute_and_evaluate.assert_awaited_once()
