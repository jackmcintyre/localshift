"""A setup that fails after async_start leaves nothing running (#1314)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.localshift as ls
from custom_components.localshift.const import PLATFORMS


class _Platforms:
    """Refuses a second setup of a registered platform, as HA does."""

    def __init__(self):
        self.registered = set()
        self.fail = None
        self.loaded_before_failing = 0

    async def forward(self, entry, platforms):
        if self.fail is not None:
            self.registered.update(list(platforms)[: self.loaded_before_failing])
            raise self.fail
        if self.registered & set(platforms):
            raise ValueError("already been setup")
        self.registered.update(platforms)

    async def unload(self, entry, platform):
        if platform not in self.registered:
            raise ValueError("Config entry was never loaded!")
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

    def build(*args):
        coordinator = MagicMock()
        coordinator.async_start = AsyncMock()
        coordinators.append(coordinator)
        return coordinator

    with (
        patch.object(ls, "LocalShiftCoordinator", side_effect=build),
        patch.object(ls, "async_register_services") as register,
        patch.object(ls, "async_unregister_services") as unregister,
    ):
        yield MagicMock(
            hass=hass,
            entry=MagicMock(),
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
    setup.hass.config_entries.async_forward_entry_unload = MagicMock()
    setup.hass.config_entries.async_loaded_entries.side_effect = KeyError

    with pytest.raises(ImportError, match="the real one"):
        await ls.async_setup_entry(setup.hass, setup.entry)
