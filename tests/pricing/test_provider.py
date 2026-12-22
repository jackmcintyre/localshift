"""Tests for pricing provider protocol."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass


def test_protocol_has_required_methods():
    """Test PricingProvider protocol defines required interface."""
    from custom_components.localshift.pricing.provider import PricingProvider

    assert hasattr(PricingProvider, "name")
    assert hasattr(PricingProvider, "read_forecasts")
    assert hasattr(PricingProvider, "is_spike")


def test_amber_provider_implements_protocol():
    """Test AmberProvider correctly implements PricingProvider."""
    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    assert provider.name == "amber"


def test_amber_provider_read_forecasts():
    """Test AmberProvider reads forecasts from separate entity."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()

    hass = MagicMock()
    forecast_state = MagicMock()
    forecast_state.attributes = {
        "forecasts": [
            {
                "start_time": "2026-03-16T12:00:00+00:00",
                "duration": 30,
                "per_kwh": 0.15,
                "spike_status": "none",
            },
            {
                "start_time": "2026-03-16T12:30:00+00:00",
                "duration": 30,
                "per_kwh": 0.85,
                "spike_status": "spike",
            },
        ]
    }
    hass.states.get.return_value = forecast_state

    slots = provider.read_forecasts(hass, "sensor.general_price")

    assert len(slots) == 2
    assert slots[0].per_kwh == 0.15
    assert slots[0].is_spike is False
    assert slots[1].per_kwh == 0.85
    assert slots[1].is_spike is True


def test_amber_provider_read_forecasts_entity_not_found():
    """Test AmberProvider returns empty list when entity not found."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    hass = MagicMock()
    hass.states.get.return_value = None

    slots = provider.read_forecasts(hass, "sensor.100h_general_price")
    assert slots == []


def test_amber_provider_read_forecasts_no_forecasts_attr():
    """Test AmberProvider returns empty list when forecasts attribute missing."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    hass = MagicMock()
    state = MagicMock()
    state.attributes = {}
    hass.states.get.return_value = state

    slots = provider.read_forecasts(hass, "sensor.100h_general_price")
    assert slots == []


def test_amber_provider_read_forecasts_skips_malformed():
    """Test AmberProvider skips malformed forecast entries."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    hass = MagicMock()
    state = MagicMock()
    state.attributes = {
        "forecasts": [
            {"start_time": "bad-ts", "per_kwh": 0.15},  # invalid timestamp
            {
                "start_time": "2026-03-16T12:00:00+00:00",
                "duration": 30,
                "per_kwh": 0.20,
                "spike_status": "none",
            },
        ]
    }
    hass.states.get.return_value = state

    slots = provider.read_forecasts(hass, "sensor.100h_general_price")
    assert len(slots) == 1
    assert slots[0].per_kwh == 0.20


def test_amber_provider_is_spike_false():
    """Test AmberProvider.is_spike returns False for non-spike entries."""
    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    assert provider.is_spike({"spike_status": "none"}) is False
    assert provider.is_spike({}) is False


def test_amber_express_provider_read_forecasts():
    """Test AmberExpressProvider reads from _price_detailed entity."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()

    hass = MagicMock()
    detailed_state = MagicMock()
    detailed_state.attributes = {
        "forecasts": [
            {
                "start_time": "2026-03-16T12:00:01+11:00",
                "end_time": "2026-03-16T12:30:00+11:00",
                "per_kwh": 0.20,
                "demand_window": False,
                "spike_status": "none",
            },
            {
                "start_time": "2026-03-16T12:30:01+11:00",
                "end_time": "2026-03-16T13:00:00+11:00",
                "per_kwh": 2.50,
                "demand_window": True,
                "spike_status": "spike",
            },
        ]
    }
    hass.states.get.return_value = detailed_state

    slots = provider.read_forecasts(hass, "sensor.amber_express_100h_general_price")

    assert len(slots) == 2
    assert slots[0].per_kwh == 0.20
    assert slots[0].duration == 30  # inferred from timestamps
    assert slots[0].is_spike is False
    assert slots[0].demand_window is False
    assert slots[1].per_kwh == 2.50
    assert slots[1].duration == 30  # inferred from timestamps
    assert slots[1].is_spike is True  # spike_status="spike"
    assert slots[1].demand_window is True


def test_amber_express_name():
    """Test AmberExpressProvider reports its provider name."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    assert provider.name == "amber_express"


def test_amber_express_v2_reads_detailed_forecast_from_main_entity():
    """Test AmberExpressProvider reads v2.0.0 ``detailedForecast`` attribute.

    amber_express v2.0.0 (2026-06-25) removed the separate ``*_price_detailed``
    entity and folded its rich forecast onto the main price entity as a
    ``detailedForecast`` attribute. When the legacy detailed entity is absent,
    the provider must read ``detailedForecast`` off the main price entity and
    normalize those slots (start_time / per_kwh / duration, is_spike from
    spike_status) exactly as it did the legacy ``forecasts``.
    """
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()

    hass = MagicMock()
    main_state = MagicMock()
    main_state.attributes = {
        # The simple HAEO list is also present on the real entity; it must be
        # ignored in favour of detailedForecast.
        "forecast": [
            {"time": "2026-03-16T12:00:00+11:00", "value": 0.20},
            {"time": "2026-03-16T12:30:00+11:00", "value": 2.50},
        ],
        "detailedForecast": [
            {
                "start_time": "2026-03-16T12:00:01+11:00",
                "end_time": "2026-03-16T12:30:00+11:00",
                "per_kwh": 0.20,
                "demand_window": False,
                "spike_status": "none",
            },
            {
                "start_time": "2026-03-16T12:30:01+11:00",
                "end_time": "2026-03-16T13:00:00+11:00",
                "per_kwh": 2.50,
                "demand_window": True,
                "spike_status": "spike",
            },
        ],
    }
    # Legacy _price_detailed entity is gone in v2.0.0 → returns None.
    hass.states.get.side_effect = lambda eid: None if "detailed" in eid else main_state

    slots = provider.read_forecasts(hass, "sensor.amber_express_100h_general_price")

    assert len(slots) == 2
    assert slots[0].per_kwh == 0.20
    assert slots[0].duration == 30
    assert slots[0].is_spike is False
    assert slots[1].per_kwh == 2.50
    assert slots[1].duration == 30
    assert slots[1].is_spike is True  # spike_status="spike"


def test_amber_express_simple_forecast_only_yields_empty():
    """Negative lock: a main entity exposing only the simple ``forecast`` list.

    The simple ``forecast`` attribute ({time, value}, used by HAEO) lacks
    start_time / per_kwh and cannot be normalized. The provider must NOT fall
    back to it — doing so was the original bug, producing a KeyError per slot.
    With the legacy detailed entity gone and no ``detailedForecast`` present,
    the result must be an empty list (no crash, no KeyError leakage).
    """
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()

    hass = MagicMock()
    main_state = MagicMock()
    main_state.attributes = {
        "forecast": [
            {"time": "2026-03-16T12:00:00+11:00", "value": 0.20},
            {"time": "2026-03-16T12:30:00+11:00", "value": 2.50},
        ],
    }
    hass.states.get.side_effect = lambda eid: None if "detailed" in eid else main_state

    slots = provider.read_forecasts(hass, "sensor.amber_express_100h_general_price")
    assert slots == []


def test_amber_express_provider_returns_empty_when_no_forecasts():
    """Test AmberExpressProvider returns empty list when no forecasts anywhere."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    hass = MagicMock()
    hass.states.get.return_value = None

    slots = provider.read_forecasts(hass, "sensor.amber_express_100h_general_price")
    assert slots == []


def test_amber_express_is_spike_true():
    """Test AmberExpressProvider.is_spike True when spike_status is "spike"."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    assert provider.is_spike({"spike_status": "spike", "demand_window": False})


def test_amber_express_auto_corrects_non_express_entity_id():
    """Test AmberExpressProvider auto-corrects non-Express entity IDs.

    When read_forecasts receives sensor.100h_general_price instead of
    sensor.amber_express_100h_general_price, it should auto-correct
    the entity ID to look up the _detailed variant with the Express prefix.
    """
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()

    hass = MagicMock()
    detailed_state = MagicMock()
    detailed_state.attributes = {
        "forecasts": [
            {
                "start_time": "2026-03-16T12:00:01+11:00",
                "end_time": "2026-03-16T12:30:00+11:00",
                "per_kwh": 0.25,
                "demand_window": False,
            },
        ]
    }

    # Mock hass.states.get to return the detailed state ONLY when
    # called with the corrected Express entity ID
    def get_state(entity_id):
        if entity_id == "sensor.amber_express_100h_general_price_detailed":
            return detailed_state
        return None

    hass.states.get.side_effect = get_state

    # Call with non-Express entity ID (what happens in production bug)
    slots = provider.read_forecasts(hass, "sensor.100h_general_price")

    # Should auto-correct and find the forecasts
    assert len(slots) == 1
    assert slots[0].per_kwh == 0.25
    assert slots[0].duration == 30


def _express_hass(existing):
    from unittest.mock import MagicMock

    hass = MagicMock()
    state = MagicMock()
    state.attributes = {
        "forecasts": [
            {
                "start_time": "2026-03-16T12:00:01+11:00",
                "end_time": "2026-03-16T12:30:00+11:00",
                "per_kwh": 0.25,
                "demand_window": False,
            }
        ]
    }
    hass.states.get.side_effect = lambda e: state if e in existing else None
    return hass


def test_amber_express_corrects_any_site_slug_from_the_stored_id():
    """The site slug comes from the stored id, not a literal (#1362)."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    hass = _express_hass({"sensor.amber_express_home_general_price_detailed"})
    slots = AmberExpressProvider().read_forecasts(hass, "sensor.home_general_price")
    assert len(slots) == 1 and slots[0].per_kwh == 0.25


def test_amber_express_leaves_an_id_alone_when_the_prefixed_entity_is_absent():
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    hass = _express_hass({"sensor.home_general_price_detailed"})
    slots = AmberExpressProvider().read_forecasts(hass, "sensor.home_general_price")
    assert len(slots) == 1  # read from the stored id as given


def test_amber_express_never_rewrites_an_already_prefixed_id():
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    hass = _express_hass({"sensor.amber_express_home_general_price_detailed"})
    AmberExpressProvider().read_forecasts(
        hass, "sensor.amber_express_home_general_price"
    )
    looked_up = [c.args[0] for c in hass.states.get.call_args_list]
    assert not any("amber_express_amber_express" in e for e in looked_up)


def test_amber_express_is_spike_false():
    """Test AmberExpressProvider.is_spike False unless spike_status is "spike"."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    assert provider.is_spike({"spike_status": "potential"}) is False
    assert provider.is_spike({"spike_status": "none"}) is False
    assert provider.is_spike({}) is False


def test_amber_express_demand_window_is_not_a_spike():
    """Issue #1104: Express's demand_window flag is the tariff's demand-charge
    period. In season (Ausgrid from 1 November) every 15:00-21:00 interval on a
    charged day carries demand_window=True with spike_status "none"; none of
    them is a price spike."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-11-02T15:00:01+11:00",
        "duration": 30,
        "per_kwh": 0.31,
        "spike_status": "none",
        "demand_window": True,
    }
    assert provider.is_spike(raw) is False
    slot = provider._normalize_slot(raw)
    assert slot.is_spike is False
    assert slot.demand_window is True


def test_normalize_slot_demand_window_only_when_boolean():
    """A missing or non-boolean flag reads as None, so the planner keeps its
    clock window for that slot (#1104)."""
    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    base = {"start_time": "2026-11-02T15:00:01+11:00", "duration": 30, "per_kwh": 0.3}
    assert provider._normalize_slot(base).demand_window is None
    assert (
        provider._normalize_slot({**base, "demand_window": "true"}).demand_window
        is None
    )
    assert (
        provider._normalize_slot({**base, "demand_window": False}).demand_window
        is False
    )


def test_amber_express_provider_skips_malformed():
    """Test AmberExpressProvider skips malformed forecast entries."""
    from unittest.mock import MagicMock

    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    hass = MagicMock()
    state = MagicMock()
    state.attributes = {
        "forecasts": [
            {"start_time": "not-a-date", "per_kwh": 0.20},  # invalid timestamp
            {
                "start_time": "2026-03-16T12:00:01+11:00",
                "end_time": "2026-03-16T12:30:00+11:00",
                "per_kwh": 0.30,
                "demand_window": False,
            },
        ]
    }
    hass.states.get.return_value = state

    slots = provider.read_forecasts(hass, "sensor.amber_express_100h_general_price")
    assert len(slots) == 1
    assert slots[0].per_kwh == 0.30


# --- Duration inference tests ---


def test_normalize_slot_infers_5min_duration_from_timestamps():
    """Test _normalize_slot infers duration=5 when no duration field present.

    Real Amber Express entries have NO duration field. Duration must be
    inferred from (end_time - start_time). Express timestamps have a :01
    second offset (e.g., 09:25:01 -> 09:30:00 = 299 seconds), which must
    round to 5 minutes.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T09:25:01+00:00",
        "end_time": "2026-03-16T09:30:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 5


def test_normalize_slot_infers_30min_duration_from_timestamps():
    """Test _normalize_slot infers duration=30 for 30-minute Express entries.

    Express 30-min entries also lack the duration field but have timestamps
    30 minutes apart (with :01 offset).
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:01+00:00",
        "end_time": "2026-03-16T10:30:00+00:00",
        "per_kwh": 0.25,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 30


def test_normalize_slot_infers_15min_duration_from_timestamps():
    """Test _normalize_slot infers duration=15 for 15-minute entries.

    _VALID_DURATIONS includes 15, so ensure the rounding works for entries
    that are approximately 15 minutes apart.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:01+00:00",
        "end_time": "2026-03-16T10:15:00+00:00",
        "per_kwh": 0.20,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 15


def test_normalize_slot_uses_explicit_duration_field():
    """Test _normalize_slot uses explicit duration field when present.

    Regular Amber entries include a duration field. It should be used
    directly without inference.
    """
    from custom_components.localshift.pricing.provider import AmberProvider

    provider = AmberProvider()
    raw = {
        "start_time": "2026-03-16T10:00:00+00:00",
        "duration": 5,
        "per_kwh": 0.15,
        "spike_status": "none",
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 5


def test_normalize_slot_defaults_to_30_without_duration_or_end_time():
    """Test _normalize_slot defaults to 30 when neither duration nor end_time.

    Fallback behavior: if we can't determine duration, assume 30 minutes.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 30


def test_normalize_slot_boundary_10min_rounds_to_5():
    """Test 10-minute gap rounds to nearest valid duration.

    10 minutes is equidistant from 5 and 15. With min() and tuple ordering
    (5, 15, 30), the first element (5) wins on tie.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:00+00:00",
        "end_time": "2026-03-16T10:10:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 5  # equidistant: min() picks first (5)


def test_normalize_slot_boundary_22min_rounds_to_15():
    """Test 22-minute gap rounds to 15 (closest valid duration).

    22 min: |22-5|=17, |22-15|=7, |22-30|=8. Closest is 15.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:00+00:00",
        "end_time": "2026-03-16T10:22:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 15


def test_normalize_slot_negative_duration_defaults_to_5():
    """Test negative duration (end_time < start_time) picks 5.

    If end_time is before start_time, delta is negative. abs() in the
    rounding means smallest valid duration (5) wins.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:30:00+00:00",
        "end_time": "2026-03-16T10:00:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)
    assert slot.duration == 5  # -30 min: abs diffs = |35|, |45|, |60|; 5 wins


def test_normalize_slot_coerces_string_per_kwh_to_float():
    """Issue #897: per_kwh arriving as a JSON string must be coerced to float.

    Same bug family as #887 (which fixed the attribute NAME). HA state
    attributes aren't guaranteed numeric — Amber/Amber Express slots can
    arrive with per_kwh as "0.25" (string). Pre-fix the ForecastSlot held the
    string verbatim, breaking downstream arithmetic and comparison.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:01+00:00",
        "end_time": "2026-03-16T10:30:00+00:00",
        "per_kwh": "0.25",  # string, not float
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)

    assert isinstance(slot.per_kwh, float)
    assert slot.per_kwh == 0.25


def test_normalize_slot_integer_per_kwh_coerced_to_float():
    """Issue #897: integer per_kwh (e.g. 0) also coerced to float for consistency."""
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()
    raw = {
        "start_time": "2026-03-16T10:00:01+00:00",
        "end_time": "2026-03-16T10:30:00+00:00",
        "per_kwh": 0,  # int (e.g. negative-price slot clamped to 0)
        "demand_window": False,
    }
    slot = provider._normalize_slot(raw)

    assert isinstance(slot.per_kwh, float)
    assert slot.per_kwh == 0.0


def test_normalize_slot_carries_estimate():
    """Issue #510 Slice 2: _normalize_slot carries the raw `estimate` flag through.

    Without this, ForecastSlot.get("estimate") always returned None in
    production (the field didn't exist on ForecastSlot at all), so the
    SLOT0_CURRENT log line's estimate=... could never read true/false from
    real Amber data.
    """
    from custom_components.localshift.pricing.provider import AmberExpressProvider

    provider = AmberExpressProvider()

    raw_settled = {
        "start_time": "2026-03-16T10:00:01+00:00",
        "end_time": "2026-03-16T10:30:00+00:00",
        "per_kwh": 0.15,
        "demand_window": False,
        "estimate": False,
    }
    raw_forecast = {
        "start_time": "2026-03-16T10:30:01+00:00",
        "end_time": "2026-03-16T11:00:00+00:00",
        "per_kwh": 0.18,
        "demand_window": False,
        "estimate": True,
    }
    raw_missing = {
        "start_time": "2026-03-16T11:00:01+00:00",
        "end_time": "2026-03-16T11:30:00+00:00",
        "per_kwh": 0.20,
        "demand_window": False,
    }

    assert provider._normalize_slot(raw_settled).estimate is False
    assert provider._normalize_slot(raw_forecast).estimate is True
    assert provider._normalize_slot(raw_missing).estimate is None
