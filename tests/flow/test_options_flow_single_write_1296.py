"""Issue #1296: a source change writes entry.data once, so it reloads once."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.localshift import _async_options_updated
from custom_components.localshift.const import (
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
)
from custom_components.localshift.flow import LocalShiftOptionsFlow

BUY = "sensor.amber_express_site_general_price"
SELL = "sensor.amber_express_site_feed_in_price"


class _Coord:
    def __init__(self, entry) -> None:
        self.setup_entry_data = dict(entry.data)
        self.async_recompute_and_evaluate = AsyncMock()

    def reschedule_daily_summary_timer(self) -> None: ...

    def reset_entity_tracking_on_options_change(self) -> None: ...


class _Rig:
    """The real flow and the real update listener over a fake config entry."""

    def __init__(self) -> None:
        self.entry = SimpleNamespace(
            entry_id="e1",
            data={
                CONF_PRICING_DATA_SOURCE: "amber",
                CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
                CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
                CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
                CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
            },
            options={"battery_target": 90},
        )
        self.entry.runtime_data = _Coord(self.entry)
        self.reloads: list[dict] = []
        self.writes = 0
        self.pending: list = []
        hass = MagicMock()
        hass.config_entries.async_update_entry = self._update
        hass.config_entries.async_schedule_reload = self._schedule_reload
        hass.states.get = MagicMock(return_value=MagicMock(state="0.2"))
        self.hass = hass

    def _update(self, entry, data=None, options=None) -> bool:
        changed = False
        if data is not None and dict(entry.data) != data:
            entry.data = dict(data)
            changed = True
            self.writes += 1
        if options is not None and dict(entry.options) != options:
            entry.options = dict(options)
            changed = True
        if changed:
            self.pending.append(_async_options_updated(self.hass, entry))
        return changed

    def _schedule_reload(self, _entry_id) -> None:
        self.reloads.append(dict(self.entry.data))

        async def _reload() -> None:
            self.entry.runtime_data = _Coord(self.entry)

        self.pending.append(_reload())

    async def drain(self) -> None:
        while self.pending:
            await self.pending.pop(0)

    def flow(self) -> tuple[LocalShiftOptionsFlow, list]:
        flow = LocalShiftOptionsFlow()
        flow.hass = self.hass
        return flow, [
            patch.object(
                LocalShiftOptionsFlow, "config_entry", property(lambda _s: self.entry)
            ),
            patch(
                "custom_components.localshift.flow.get_notify_services",
                AsyncMock(return_value=["notify.x"]),
            ),
            patch(
                "custom_components.localshift.flow.get_weather_entities",
                AsyncMock(return_value=[]),
            ),
            patch.object(
                LocalShiftOptionsFlow,
                "_build_entity_mappings_schema",
                lambda *_a, **_k: None,
            ),
            patch.object(
                LocalShiftOptionsFlow,
                "async_show_form",
                lambda _s, **k: {"type": "form", "step_id": k.get("step_id")},
            ),
        ]


async def test_source_change_is_one_write_one_reload_with_consistent_data() -> None:
    rig = _Rig()
    flow, patches = rig.flow()
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        await flow.async_step_options_pricing_source({
            CONF_PRICING_DATA_SOURCE: "amber_express"
        })
        await rig.drain()
        assert rig.reloads == []  # nothing written yet
        await flow.async_step_entity_mappings({
            CONF_PRICING_GENERAL_PRICE: BUY,
            CONF_PRICING_FEED_IN_PRICE: SELL,
        })
        await rig.drain()

    assert len(rig.reloads) == 1
    data = rig.reloads[0]
    assert data[CONF_PRICING_DATA_SOURCE] == "amber_express"
    assert data[CONF_PRICING_GENERAL_PRICE] == BUY
    assert data[CONF_PRICING_GENERAL_FORECAST] == ""


async def test_abandoning_after_step_one_changes_nothing() -> None:
    rig = _Rig()
    before = dict(rig.entry.data)
    flow, patches = rig.flow()
    with patches[0], patches[1], patches[2], patches[3], patches[4]:
        await flow.async_step_options_pricing_source({
            CONF_PRICING_DATA_SOURCE: "amber_express"
        })
        await rig.drain()
        await asyncio.sleep(0)

    assert rig.entry.data == before
    assert rig.writes == 0
    assert rig.reloads == []
