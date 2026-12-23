"""The saved switches rule before the switch platform loads (#1318).

The grid-charging listener is registered in ``async_start``; the switch entities
that used to be the only thing seeding the coordinator's switch state are built
after it returns.
"""

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import State

from custom_components.localshift.const import (
    SWITCH_AUTOMATION_ENABLED,
    SWITCH_DEFAULTS,
    SWITCH_DRY_RUN,
)
from custom_components.localshift.switch import SWITCH_KEYS, LocalShiftSwitch

SUB = "custom_components.localshift.services.subscription_manager"
MACHINE = "custom_components.localshift.state.machine"
GRID_SWITCH = "switch.my_home_allow_charging_from_grid"


async def _start(coordinator, hass):
    """async_start with timers and subscriptions captured; return the listener."""
    queued = []
    hass.async_create_task = MagicMock(
        side_effect=lambda coro, name=None: queued.append(coro)
    )
    with (
        patch(f"{SUB}.async_track_state_change_event"),
        patch(f"{SUB}.async_track_time_interval"),
        patch(f"{SUB}.async_track_time_change"),
        patch(f"{MACHINE}.async_track_state_change_event") as track,
    ):
        await coordinator.async_start()
    for coro in queued:  # start-up's own background tasks
        coro.close()
    return track.call_args.args[2]


async def _report_grid_charging_on(listener, hass) -> list:
    """Deliver the grid-charging switch's first 'on'; return the turn_off calls."""
    queued = []
    hass.async_create_task = MagicMock(
        side_effect=lambda coro, name=None: queued.append(coro)
    )
    hass.services.async_call.reset_mock()
    event = MagicMock()
    event.data = {
        "old_state": State(GRID_SWITCH, "unavailable"),
        "new_state": State(GRID_SWITCH, "on"),
    }
    listener(event)
    for coro in queued:
        await coro
    return [
        c
        for c in hass.services.async_call.call_args_list
        if c.args[:2] == ("switch", "turn_off")
    ]


@pytest.mark.usefixtures("mock_storage", "mock_recorder")
class TestRestartBeforeTheSwitchPlatform:
    async def test_restart_mid_grid_charge_leaves_the_charge_alone(
        self, coordinator, mock_hass_with_services
    ) -> None:
        hass = mock_hass_with_services
        # An empty demand window, so the wall clock cannot fall inside it.
        coordinator.entry.options.update({
            "demand_window_start": "00:00:00",
            "demand_window_end": "00:00:00",
        })
        listener = await _start(coordinator, hass)

        assert coordinator._state_machine.startup_grace_until is not None
        assert await _report_grid_charging_on(listener, hass) == []

    @pytest.mark.parametrize(
        "saved",
        [
            {
                "switch_state_automation_enabled": False,
                "manual_battery_mode": "grid_charging",
            },
            {"switch_state_dry_run": True},
        ],
        ids=["manual grid charge", "dry run"],
    )
    async def test_saved_state_rules_before_the_switch_entities_exist(
        self, coordinator, mock_hass_with_services, saved
    ) -> None:
        coordinator.entry.options.update(saved)
        hass = mock_hass_with_services
        listener = await _start(coordinator, hass)
        # Past the grace, so only the saved state can hold the listener back.
        coordinator._state_machine._startup_grace_until = None

        assert await _report_grid_charging_on(listener, hass) == []

    async def test_seeded_values_match_what_the_switch_platform_sets(
        self, coordinator, mock_hass_with_services
    ) -> None:
        entry = coordinator.entry
        entry.options.update({
            "switch_state_dry_run": True,
            "switch_state_automation_enabled": False,
        })
        await _start(coordinator, mock_hass_with_services)
        seeded = dict(coordinator._switch_states)

        assert seeded[SWITCH_DRY_RUN] is True
        assert seeded[SWITCH_AUTOMATION_ENABLED] is False
        assert set(seeded) == set(SWITCH_KEYS) == set(SWITCH_DEFAULTS)

        coordinator._switch_states.clear()
        for key in SWITCH_KEYS:
            LocalShiftSwitch(coordinator, entry, key)
        assert coordinator._switch_states == seeded
