"""#1315: a write to an unavailable entity fails, and unknown never verifies.

Home Assistant's entity service helper skips an unavailable (or missing) entity
without raising, so a write against one is delivered to nothing. It must not
read as a success, and an unreadable switch must not read as "off".
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.localshift.const import DEFAULT_ENTITY_IDS
from custom_components.localshift.integration.client import PowerwallServiceClient
from custom_components.localshift.integration.controller import BatteryController


def _ids(key: str) -> str:
    return DEFAULT_ENTITY_IDS.get(key, f"entity.{key}")


GRID_SWITCH = _ids("teslemetry_allow_charging_from_grid")
OPERATION_MODE = _ids("teslemetry_operation_mode")
RESERVE = _ids("teslemetry_backup_reserve")
EXPORT_MODE = _ids("teslemetry_allow_export")


def _state(value: str) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        state=value, attributes={}, last_updated=now, last_reported=now
    )


class _Hass:
    """A state dict and a service bus that skips unavailable entities like HA."""

    def __init__(self, states: dict[str, SimpleNamespace]) -> None:
        self._states = dict(states)
        self.delivered: list[tuple[str, str, dict]] = []
        self.attempted: list[tuple[str, str, dict]] = []  # every call, skipped or not
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._async_call)

    async def _async_call(self, domain, service, data, blocking=False, **_kw):
        self.attempted.append((domain, service, dict(data)))
        state = self._states.get(data["entity_id"])
        if state is None or state.state == "unavailable":
            return  # HA: skipped, no exception
        self.delivered.append((domain, service, dict(data)))
        # a delivered switch call moves the switch
        if domain == "switch":
            self._states[data["entity_id"]] = _state(
                "on" if service == "turn_on" else "off"
            )


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("asyncio.sleep", new=AsyncMock()):
        yield


@pytest.mark.parametrize("value", ["unavailable", None], ids=["unavailable", "missing"])
@pytest.mark.parametrize("allowed", [False, True])
async def test_grid_charging_write_is_a_failure_when_the_switch_is_unavailable(
    value, allowed
):
    states = {} if value is None else {GRID_SWITCH: _state(value)}
    hass = _Hass(states)
    client = PowerwallServiceClient(hass, _ids)
    assert await client.set_grid_charging_allowed(allowed) is False
    assert hass.delivered == []
    assert hass.attempted == []  # refused before the service was awaited


async def test_grid_charging_off_is_not_verified_when_the_switch_goes_unreadable():
    """The switch reads fine before the call and 'unknown' after: no verified success."""
    hass = _Hass({GRID_SWITCH: _state("on")})
    client = PowerwallServiceClient(hass, _ids)

    async def _then_unknown(domain, service, data, blocking=False, **_kw):
        hass.delivered.append((domain, service, dict(data)))
        hass._states[data["entity_id"]] = _state("unknown")

    hass.services.async_call = _then_unknown
    assert await client.set_grid_charging_allowed(False) is False
    assert len(hass.delivered) == 3  # retried, never verified


async def test_grid_charging_write_still_verifies_when_the_switch_is_readable():
    hass = _Hass({GRID_SWITCH: _state("on")})
    client = PowerwallServiceClient(hass, _ids)
    assert await client.set_grid_charging_allowed(False) is True
    assert [c[1] for c in hass.delivered] == ["turn_off"]


@pytest.mark.parametrize(
    ("entity", "call"),
    [
        (OPERATION_MODE, lambda c: c.set_operation_mode("self_consumption")),
        (RESERVE, lambda c: c.set_backup_reserve(40)),
        (EXPORT_MODE, lambda c: c.set_export_mode("pv_only")),
    ],
    ids=["operation_mode", "backup_reserve", "export_mode"],
)
@pytest.mark.parametrize("value", ["unavailable", None], ids=["unavailable", "missing"])
async def test_write_is_a_failure_when_the_target_is_unavailable(entity, call, value):
    hass = _Hass({} if value is None else {entity: _state(value)})
    client = PowerwallServiceClient(hass, _ids)
    assert await call(client) is False
    assert hass.delivered == []
    assert hass.attempted == []  # refused before the service was awaited


async def test_a_write_to_an_available_entity_is_delivered():
    hass = _Hass({OPERATION_MODE: _state("autonomous"), RESERVE: _state("10")})
    client = PowerwallServiceClient(hass, _ids)
    assert await client.set_operation_mode("self_consumption") is True
    assert await client.set_backup_reserve(40) is True
    assert len(hass.delivered) == 2


async def test_a_state_the_entity_cannot_name_is_still_written():
    """'unknown' is not skipped by Home Assistant, so the write is not refused."""
    hass = _Hass({RESERVE: _state("unknown")})
    client = PowerwallServiceClient(hass, _ids)
    assert await client.set_backup_reserve(40) is True
    assert len(hass.delivered) == 1


@pytest.mark.parametrize(
    "reserve_write", ["set_proactive_export_reserve", "set_self_consumption_reserve"]
)
async def test_a_reserve_only_write_is_a_failure_on_an_unavailable_number(
    reserve_write,
):
    hass = _Hass({RESERVE: _state("unavailable")})
    controller = BatteryController(hass, _ids)
    assert await getattr(controller, reserve_write)(40) is False
    assert hass.delivered == []
    assert hass.attempted == []  # refused before the service was awaited


async def test_a_refused_write_records_why():
    client = PowerwallServiceClient(_Hass({RESERVE: _state("unavailable")}), _ids)
    assert await client.set_backup_reserve(40) is False
    assert client.last_failure == f"{RESERVE} is unavailable, write refused"


async def test_a_write_error_records_why_and_a_later_success_clears_it():
    hass = _Hass({RESERVE: _state("10")})
    client = PowerwallServiceClient(hass, _ids)

    async def _boom(*_a, **_k):
        raise RuntimeError("cloud said no")

    real = hass.services.async_call
    hass.services.async_call = _boom
    assert await client.set_backup_reserve(40) is False
    assert "cloud said no" in client.last_failure

    hass.services.async_call = real
    assert await client.set_backup_reserve(40) is True
    assert client.last_failure is None


async def test_a_grid_write_that_never_verifies_records_why():
    hass = _Hass({GRID_SWITCH: _state("on")})

    async def _then_unknown(domain, service, data, blocking=False, **_kw):
        hass._states[data["entity_id"]] = _state("unknown")

    hass.services.async_call = _then_unknown
    client = PowerwallServiceClient(hass, _ids)
    assert await client.set_grid_charging_allowed(False) is False
    assert "not confirmed" in client.last_failure


def test_the_controller_exposes_the_clients_reason():
    controller = BatteryController(_Hass({}), _ids)
    controller._service_client.last_failure = "why"
    assert controller.last_write_failure == "why"


def test_the_controller_can_forget_the_reason():
    controller = BatteryController(_Hass({}), _ids)
    controller._service_client.last_failure = "why"
    controller.clear_write_failure()
    assert controller.last_write_failure is None
