"""A setup that fails after async_start leaves nothing running (#1314)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.localshift as ls
from custom_components.localshift.const import PLATFORMS


class _EntityPlatform:
    """Compared by identity, as HA's is."""

    def __init__(self, domain, config_entry):
        self.domain = domain
        self.config_entry = config_entry


class _Platforms:
    """Behaves as HA does: a repeat setup or a stray unload is logged, not raised."""

    def __init__(self):
        self.registered = set()
        self.fail = None
        self.loaded_before_failing = 0
        self.errors = []
        # HA never drops an unloaded platform from its list.
        self.listed = []

    def register(self, entry, platforms):
        self.registered.update(platforms)
        self.listed += [_EntityPlatform(p, entry) for p in platforms]

    async def forward(self, entry, platforms):
        if self.fail is not None:
            self.register(entry, list(platforms)[: self.loaded_before_failing])
            raise self.fail
        for platform in self.registered & set(platforms):
            self.errors.append(f"{platform} has already been setup")
        self.register(entry, platforms)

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

    def build(*args):
        coordinator = MagicMock()
        coordinator.async_start = AsyncMock()
        coordinators.append(coordinator)
        return coordinator

    with (
        patch.object(ls, "LocalShiftCoordinator", side_effect=build),
        patch.object(
            ls.entity_platform,
            "async_get_platforms",
            lambda *args: list(platforms.listed),
        ),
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


@pytest.mark.parametrize("loaded", [0, 2], ids=["bad import", "part way"])
async def test_a_failure_after_a_reload_unloads_only_what_it_loaded(setup, loaded):
    await ls.async_setup_entry(setup.hass, setup.entry)
    for platform in PLATFORMS:
        await setup.platforms.unload(setup.entry, platform)

    setup.platforms.fail = ImportError("bad sensor")
    setup.platforms.loaded_before_failing = loaded
    for _ in range(2):
        with pytest.raises(ImportError):
            await ls.async_setup_entry(setup.hass, setup.entry)

    assert setup.platforms.registered == set()
    assert setup.platforms.errors == []


@pytest.mark.parametrize("how", ["hung", "cancelled"])
async def test_the_original_error_survives_a_cleanup_that_does_not_finish(setup, how):
    setup.platforms.fail = ImportError("the real one")
    setup.platforms.loaded_before_failing = 1

    async def stuck_unload(entry, platform):
        if how == "cancelled":
            raise asyncio.CancelledError
        await asyncio.Event().wait()

    setup.hass.config_entries.async_forward_entry_unload = stuck_unload
    with patch.object(ls, "CLEANUP_GRACE_SECONDS", 0.01):
        with pytest.raises(ImportError, match="the real one"):
            await asyncio.wait_for(ls.async_setup_entry(setup.hass, setup.entry), 2)
    for other in asyncio.all_tasks() - {asyncio.current_task()}:
        other.cancel()
