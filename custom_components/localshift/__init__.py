"""The LocalShift integration.

Automated Tesla Powerwall battery control based on pricing data,
solar forecasts, and demand window timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_platform

from .bookings import async_register_services, async_unregister_services
from .const import DOMAIN, PLATFORMS, SWITCH_SPIKE_DISCHARGE_ENABLED
from .coordinator import LocalShiftCoordinator
from .switch import SWITCH_STATE_PREFIX

_LOGGER = logging.getLogger(__name__)

type LocalShiftConfigEntry = ConfigEntry[LocalShiftCoordinator]

# How long a failed setup waits for its own cleanup, and again after a cancel.
CLEANUP_GRACE_SECONDS = 10.0


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring an entry written by an older release up to date.

    1.1 -> 1.2 (issue #1120): spike export ships switched OFF. Entries from
    before this release stored switch.localshift_spike_discharge_enabled ON
    (its old default), so it is turned OFF here, once; Home Assistant stores
    the new minor version and never runs this again, so the owner's own
    choice after that persists across restarts.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        option_key = f"{SWITCH_STATE_PREFIX}{SWITCH_SPIKE_DISCHARGE_ENABLED}"
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, option_key: False}, minor_version=2
        )
        _LOGGER.warning(
            "Spike export starts OFF in this release (issue #1120): "
            "switch.localshift_spike_discharge_enabled turned off once"
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LocalShiftConfigEntry) -> bool:
    """Set up LocalShift from a config entry."""
    coordinator = LocalShiftCoordinator(hass, entry)
    entry.runtime_data = coordinator

    # Start listening to external entities. Home Assistant does not unload an
    # entry whose setup raised or was cancelled, so any failure from here must
    # drop the coordinator's own shutdown listener and timers, or they keep
    # commanding the battery and race the next setup's coordinator (Issues
    # #1148, #1314).
    # Home Assistant keeps unloaded platforms in this list, so note the old ones.
    old_platforms = list(entity_platform.async_get_platforms(hass, DOMAIN))
    try:
        await coordinator.async_start()

        # Forward setup to all platforms
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        async_register_services(hass)
    except BaseException:
        coordinator.stop_listening()
        # Its own task, so that a second cancel (a shutdown on top of a setup
        # timeout) does not cut the cleanup short. It is waited for, so that a
        # reload does not normally start beside it, but only up to the limit.
        cleanup = hass.async_create_task(
            _async_discard_partial_setup(hass, entry, old_platforms),
            "localshift_discard_partial_setup",
        )
        try:
            await asyncio.wait({cleanup}, timeout=CLEANUP_GRACE_SECONDS)
        except asyncio.CancelledError:
            await asyncio.wait({cleanup}, timeout=CLEANUP_GRACE_SECONDS)
            raise
        raise

    # Listen for options updates
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _LOGGER.info("LocalShift integration set up successfully")
    return True


async def _async_discard_partial_setup(
    hass: HomeAssistant,
    entry: LocalShiftConfigEntry,
    old_platforms: list[entity_platform.EntityPlatform],
) -> None:
    """Remove what a failed setup left behind, so the next one can succeed.

    A platform still registered would refuse to be set up again. Only the
    platforms this setup registered are unloaded: Home Assistant logs a
    traceback for unloading any other. Errors are swallowed, as the caller
    re-raises the failure that matters.
    """
    registered = [
        platform.domain
        for platform in entity_platform.async_get_platforms(hass, DOMAIN)
        if platform.config_entry is entry and platform not in old_platforms
    ]
    for platform in registered:
        with contextlib.suppress(Exception):
            await hass.config_entries.async_forward_entry_unload(entry, platform)
    with contextlib.suppress(Exception):
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            async_unregister_services(hass)


async def async_unload_entry(hass: HomeAssistant, entry: LocalShiftConfigEntry) -> bool:
    """Unload a LocalShift config entry.

    Platforms first, and the coordinator only once they are gone (Issue
    #1149). If the platforms refuse to unload, Home Assistant keeps the entry
    loaded; a coordinator stopped ahead of that would leave it loaded with no
    battery control until the next restart, because a stopped coordinator
    never evaluates again.
    """
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    coordinator: LocalShiftCoordinator = entry.runtime_data
    await coordinator.async_stop()
    if not hass.config_entries.async_loaded_entries(DOMAIN):
        async_unregister_services(hass)
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: LocalShiftConfigEntry
) -> None:
    """Handle options update — trigger a re-evaluation with new thresholds.

    This is the SOLE recompute trigger for entity writes (number/switch/select
    platform writes and options-flow saves) — issue #975. HA's config-entry
    update mechanism fires this listener once per persisted change, so
    platform code must not also call coordinator.async_recompute_and_evaluate()
    after persisting an option, or the decision fingerprint gets invalidated
    twice per write. Do not re-add a platform-side call here.

    One deliberate platform-side call remains (issue #1029): BatteryModeSelect's
    "automatic" branch recomputes itself only when the persist changed nothing,
    because HA does not fire this listener for an unchanged entry.
    """
    coordinator: LocalShiftCoordinator = entry.runtime_data
    if dict(entry.data) != coordinator.setup_entry_data:
        # Issue #1296: the pricing source and entity mappings live in entry.data
        # and are wired once at start (provider, validator, subscriptions), so a
        # change there is only half applied until a reload rebuilds all of it.
        # Option and entity writes change entry.options only, and stay on the
        # cheap recompute below. The reload re-evaluates on start.
        _LOGGER.info("LocalShift entry data changed, reloading")
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    # Reschedule daily summary timer in case demand_window_end changed
    coordinator.reschedule_daily_summary_timer()
    # Reset entity tracking for any changed entities (e.g., weather_entity)
    # This clears broken status and allows recovery without restart
    coordinator.reset_entity_tracking_on_options_change()
    await coordinator.async_recompute_and_evaluate()
    _LOGGER.info("LocalShift options updated, re-evaluating")
