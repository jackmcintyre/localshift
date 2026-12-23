"""A setup that fails after async_start leaves nothing running (#1314)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.localshift as ls
from custom_components.localshift.const import PLATFORMS


class _Platforms:
    """Behaves as HA does: a repeat setup or a stray unload is logged, not raised."""

    def __init__(self):
        self.registered = set()
        self.fail = None
        self.loaded_before_failing = 0
        self.errors = []

    async def forward(self, entry, platforms):
        if self.fail is not None:
            self.registered.update(list(platforms)[: self.loaded_before_failing])
            raise self.fail
        for platform in self.registered & set(platforms):
            self.errors.append(f"{platform} has already been setup")
        self.registered.update(platforms)

    async def unload(self, entry, platform):
        if platform not in self.registered:
            self.errors.append(f"{platform}: Config entry was never loaded!")
            return False
        self.registered.remove(platform)
        return True


@pytest.fixture
def setup():
    platforms = _Platforms()
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = platforms.forward
    hass.config_entries.async_forward_entry_unload = platforms.unload
    hass.config_entries.async_loaded_entries.return_value = []
    coordinators = []
    entry = MagicMock()
    hass.async_create_task = lambda coro, *args: asyncio.ensure_future(coro)

    def registered_platforms(*args):
        return [
            SimpleNamespace(domain=domain, config_entry=entry)
            for domain in sorted(platforms.registered)
        ]

    def build(*args):
        coordinator = MagicMock()
        coordinator.async_start = AsyncMock()
        coordinators.append(coordinator)
        return coordinator

    with (
        patch.object(ls, "LocalShiftCoordinator", side_effect=build),
        patch.object(ls.entity_platform, "async_get_platforms", registered_platforms),
        patch.object(ls, "async_register_services") as register,
        patch.object(ls, "async_unregister_services") as unregister,
    ):
        yield MagicMock(
            hass=hass,
            entry=entry,
            platforms=platforms,
            coordinators=coordinators,
            register=register,
            unregister=unregister,
        )


def _running(setup):
    return [c for c in setup.coordinators if not c.stop_listening.called]


@pytest.mark.parametrize("loaded", [0, 2], ids=["bad import", "part way"])
@pytest.mark.parametrize(
    "error", [ImportError("bad sensor"), asyncio.CancelledError()], ids=repr
)
async def test_a_failed_forward_stops_the_coordinator_and_allows_a_reload(
    setup, error, loaded
):
    setup.platforms.fail = error
    setup.platforms.loaded_before_failing = loaded

    with pytest.raises(type(error)) as raised:
        await ls.async_setup_entry(setup.hass, setup.entry)

    assert raised.value is error
    assert _running(setup) == []
    assert setup.platforms.registered == set()

    setup.platforms.fail = None
    await ls.async_setup_entry(setup.hass, setup.entry)

    assert _running(setup) == setup.coordinators[1:]
    assert setup.platforms.registered == set(PLATFORMS)
    assert setup.platforms.errors == []


async def test_a_failed_service_registration_cleans_up(setup):
    setup.register.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await ls.async_setup_entry(setup.hass, setup.entry)

    assert _running(setup) == []
    assert setup.platforms.registered == set()
    setup.unregister.assert_called_once_with(setup.hass)


async def test_a_cancelled_start_stops_the_coordinator(setup):
    error = asyncio.CancelledError()
    with patch.object(ls, "LocalShiftCoordinator") as build:
        build.return_value.async_start = AsyncMock(side_effect=error)
        with pytest.raises(asyncio.CancelledError):
            await ls.async_setup_entry(setup.hass, setup.entry)

    build.return_value.stop_listening.assert_called_once()


async def test_cleanup_errors_do_not_hide_the_original(setup):
    setup.platforms.fail = ImportError("the real one")
    setup.platforms.loaded_before_failing = 2
    setup.hass.config_entries.async_forward_entry_unload = MagicMock()
    setup.hass.config_entries.async_loaded_entries.side_effect = KeyError

    with pytest.raises(ImportError, match="the real one"):
        await ls.async_setup_entry(setup.hass, setup.entry)


async def test_a_second_cancel_does_not_cut_the_cleanup_short(setup):
    setup.platforms.fail = asyncio.CancelledError()
    setup.platforms.loaded_before_failing = 3
    unload = setup.platforms.unload
    unloading = asyncio.Event()

    async def slow_unload(entry, platform):
        unloading.set()
        await asyncio.sleep(0)
        return await unload(entry, platform)

    setup.hass.config_entries.async_forward_entry_unload = slow_unload
    task = asyncio.ensure_future(ls.async_setup_entry(setup.hass, setup.entry))
    await unloading.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Done by the time setup gives up, so no reload can start beside it.
    assert setup.platforms.registered == set()


async def test_a_hung_cleanup_does_not_hold_a_cancelled_setup(setup):
    setup.platforms.fail = asyncio.CancelledError()
    setup.platforms.loaded_before_failing = 1
    unloading = asyncio.Event()

    async def hung_unload(entry, platform):
        unloading.set()
        await asyncio.Event().wait()

    setup.hass.config_entries.async_forward_entry_unload = hung_unload
    with patch.object(ls, "CLEANUP_GRACE_SECONDS", 0.01):
        task = asyncio.ensure_future(ls.async_setup_entry(setup.hass, setup.entry))
        await unloading.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    for other in asyncio.all_tasks() - {asyncio.current_task()}:
        other.cancel()
