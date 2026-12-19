"""Unit tests for flow.validators (notify-service validation and lookup)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.localshift.const import CONF_NOTIFY_SERVICE
from custom_components.localshift.flow.validators import (
    get_current_notify_service,
    validate_notify_service,
)


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ("", "Notify service is required"),
        ("mobile_app_phone", "Notify service must start with 'notify.'"),
        ("notify.other", None),
        ("notify.missing", "Notify service 'missing' not found in notify"),
    ],
)
async def test_validate_notify_service(service, expected):
    hass = MagicMock()
    hass.services.async_services.return_value = {"notify": {"other": object()}}
    assert await validate_notify_service(hass, service) == expected


async def test_validate_notify_service_unknown_domain():
    hass = MagicMock()
    hass.services.async_services.return_value = {}
    assert (
        await validate_notify_service(hass, "notify.x")
        == "Notify domain 'notify' not found"
    )


def test_get_current_notify_service_prefers_options_then_data():
    both = SimpleNamespace(
        options={CONF_NOTIFY_SERVICE: "notify.a"},
        data={CONF_NOTIFY_SERVICE: "notify.b"},
    )
    data_only = SimpleNamespace(options={}, data={CONF_NOTIFY_SERVICE: "notify.b"})
    neither = SimpleNamespace(options={}, data={})
    assert get_current_notify_service(both) == "notify.a"
    assert get_current_notify_service(data_only) == "notify.b"
    assert get_current_notify_service(neither) == ""
