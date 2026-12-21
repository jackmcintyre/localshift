"""Issue #1369: a hung battery service call is bounded and fails the write."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.localshift.const import (
    SERVICE_CALL_TIMEOUT_SECONDS,
    BatteryMode,
)
from custom_components.localshift.integration import client as client_module
from custom_components.localshift.integration.client import PowerwallServiceClient
from tests.coordinator.test_manual_write_serialised import _rig

_SHORT = 0.05


@pytest.fixture(autouse=True)
def _short_timeout(monkeypatch) -> None:
    monkeypatch.setattr(client_module, "SERVICE_CALL_TIMEOUT_SECONDS", _SHORT)


def _hung_client() -> tuple[PowerwallServiceClient, MagicMock]:
    hass = MagicMock()

    async def _hang(*_a, **_k) -> None:
        await asyncio.Event().wait()

    hass.services.async_call = AsyncMock(side_effect=_hang)
    # present but unreadable: the write goes out and a switch never verifies
    hass.states.get.return_value = SimpleNamespace(state="unknown")
    return PowerwallServiceClient(hass, lambda key: f"entity.{key}"), hass


def test_timeout_is_a_sane_single_constant() -> None:
    assert 30 < SERVICE_CALL_TIMEOUT_SECONDS <= 120


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.set_export_mode("battery_ok"),
        lambda c: c.set_operation_mode("self_consumption"),
        lambda c: c.set_backup_reserve(100),
    ],
)
async def test_hung_call_times_out_and_is_a_failed_write(call) -> None:
    client, hass = _hung_client()
    result = await asyncio.wait_for(call(client), timeout=2)
    assert result is False
    assert hass.services.async_call.await_count == 1


async def test_hung_grid_charging_call_times_out_on_every_attempt(monkeypatch) -> None:
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    client, hass = _hung_client()
    assert await asyncio.wait_for(client.set_grid_charging_allowed(True), 2) is False
    assert hass.services.async_call.await_count == 3  # the existing retry loop


async def test_a_call_inside_the_bound_is_unaffected() -> None:
    client, hass = _hung_client()
    hass.services.async_call = AsyncMock(return_value=None)
    assert await client.set_backup_reserve(100) is True
    hass.services.async_call.assert_awaited_once_with(
        "number",
        "set_value",
        {"entity_id": "entity.teslemetry_backup_reserve", "value": 100},
        blocking=True,
    )


async def test_an_outer_cancel_is_not_turned_into_a_timeout(monkeypatch) -> None:
    monkeypatch.setattr(client_module, "SERVICE_CALL_TIMEOUT_SECONDS", 30)
    client, _hass = _hung_client()
    task = asyncio.create_task(client.set_backup_reserve(100))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_manual_write_queued_behind_a_hung_call_finishes_and_releases_the_lock() -> (
    None
):
    """The #1368 review probe: a second manual write behind a hung write.

    Every reserve write hangs here, so the second manual write fails too. What
    changes with the bound is that both calls finish and the lock is released.
    """
    coordinator, machine, powerwall, select, _switch, _n = _rig(
        BatteryMode.GRID_CHARGING
    )
    client, hass = _hung_client()
    powerwall.set_backup_reserve = client.set_backup_reserve  # every write hangs
    coordinator.set_switch_state("automation_enabled", False)

    first = asyncio.create_task(select.async_select_option("grid_charging"))
    for _ in range(20):
        await asyncio.sleep(0)
    second = asyncio.create_task(select.async_select_option("self_consumption"))

    await asyncio.wait_for(asyncio.gather(first, second), timeout=3)

    assert hass.services.async_call.await_count >= 2  # both writes were attempted
    assert powerwall.hw["backup_reserve"] == 10  # and both were reported as failed
    assert not machine.in_mode_transition
    await asyncio.wait_for(machine._evaluate_lock.acquire(), timeout=1)
    machine._evaluate_lock.release()


async def test_grid_charging_retries_stop_once_dry_run_goes_on(monkeypatch) -> None:
    """Issue #1374: no identical call lands after Dry Run goes on."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states.get.return_value = SimpleNamespace(state="unknown")  # never reflects
    dry = {"on": False}

    async def _on_after_first(*_a, **_k) -> None:
        dry["on"] = True

    hass.services.async_call.side_effect = _on_after_first
    client = PowerwallServiceClient(
        hass, lambda key: f"entity.{key}", lambda: dry["on"]
    )
    assert await client.set_grid_charging_allowed(True) is False
    assert hass.services.async_call.await_count == 1
    assert client.dry_run_stopped is True
