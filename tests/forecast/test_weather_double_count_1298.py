"""Issue #1298: the weather adjustment must not count the temperature twice."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.localshift.const import CONF_WEATHER_ENTITY
from custom_components.localshift.forecast.load import LoadForecaster
from custom_components.localshift.learning.correlation import WeatherCorrelation

MILD_KW, SLOPE = 1.0, 0.2  # 1.0 kW when mild, +0.2 kW per degree over 24


def _house() -> tuple[LoadForecaster, float]:
    entry = MagicMock()
    entry.options = {}
    entry.data = {CONF_WEATHER_ENTITY: "weather.home"}
    with patch("custom_components.localshift.learning.correlation.Store") as store:
        store.return_value = AsyncMock()
        correlation = WeatherCorrelation(MagicMock(), entry)
    observed: list[float] = []
    for _ in range(24):
        correlation.learn_from_sample(15, 22.0, MILD_KW)
        observed.append(MILD_KW)
    for i in range(24):
        temp = 26.0 + (i % 7)
        load = MILD_KW + SLOPE * (temp - 24.0)
        correlation.learn_from_sample(15, temp, load)
        observed.append(load)
    profile_kw = sum(observed) / len(observed)
    return LoadForecaster(entry, weather_correlation=correlation), profile_kw


def _forecast(current_hour, current_load_kw, temperature=30.0):
    forecaster, profile_kw = _house()
    return forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={h: profile_kw for h in range(24)},
        slot_hour=15,
        current_hour=current_hour,
        current_load_kw=current_load_kw,
        temperature=temperature,
    ), profile_kw


def test_a_warm_hour_is_forecast_once_not_twice() -> None:
    (forecast_kw, source), _profile = _forecast(None, 0.0)
    truth_kw = MILD_KW + SLOPE * (30.0 - 24.0)  # a house exactly on the line
    assert source == "weather_cooling"
    assert forecast_kw == pytest.approx(truth_kw, abs=0.1)


def test_a_live_load_base_gets_no_weather_adjustment() -> None:
    (forecast_kw, source), _profile = _forecast(15, 2.4)
    assert "weather" not in source
    assert forecast_kw == pytest.approx(2.4, abs=0.3)


def test_a_mild_hour_is_untouched() -> None:
    (forecast_kw, source), profile_kw = _forecast(None, 0.0, temperature=22.0)
    assert source != "weather_cooling"
    assert forecast_kw == pytest.approx(profile_kw, abs=0.01)


def test_a_warmer_hour_is_never_forecast_lower() -> None:
    """Property: across temperatures the forecast never falls as it warms."""
    forecaster, profile_kw = _house()
    previous = 0.0
    for tenth in range(150, 450):  # 15.0 C to 44.9 C, across both thresholds
        kw, _ = forecaster.estimate_hourly_consumption_kw(
            hourly_avg_kw={h: profile_kw for h in range(24)},
            slot_hour=15,
            current_hour=None,
            current_load_kw=0.0,
            temperature=tenth / 10,
        )
        if tenth / 10 >= 22.0:  # above the cold side, load rises with heat
            assert kw >= previous - 1e-9, tenth / 10
            previous = kw


def test_the_profile_is_the_anchor_not_the_mild_mean() -> None:
    forecaster, profile_kw = _house()
    kw, _ = forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={h: profile_kw * 1.5 for h in range(24)},  # a weighted profile
        slot_hour=15,
        current_hour=None,
        current_load_kw=0.0,
        temperature=30.0,
    )
    assert kw > profile_kw * 1.5


def test_decay_blend_is_adjusted_on_its_profile_share_only() -> None:
    entry = MagicMock()
    entry.options = {}
    weather = MagicMock()
    weather.get_coefficients_for_hour.return_value = MagicMock(confidence="high")
    weather.predict_load.side_effect = lambda hour, temperature, base_load_kw: (
        base_load_kw + 1.0,
        "weather_cooling",
    )
    forecaster = LoadForecaster(entry, weather_correlation=weather)
    kw, source = forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={h: 1.0 for h in range(24)},
        slot_hour=11,
        current_hour=10,  # one hour ahead: a decay blend of live and profile
        current_load_kw=2.0,
        recent_load_kw=2.0,
        temperature=30.0,
    )
    assert source == "weather_cooling"
    base = 0.8 * 0.8 * 2.0 + (1 - 0.8 * 0.8) * 1.0
    assert kw == pytest.approx(base + (1 - 0.8 * 0.8) * 1.0, abs=0.01)


def test_a_fallback_from_current_load_is_not_adjusted() -> None:
    entry = MagicMock()
    entry.options = {}
    weather = MagicMock()
    weather.get_coefficients_for_hour.return_value = MagicMock(confidence="high")
    weather.predict_load.return_value = (9.0, "weather_cooling")
    forecaster = LoadForecaster(entry, weather_correlation=weather)
    kw, source = forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={},
        slot_hour=10,
        current_hour=11,
        current_load_kw=0.45,
        recent_load_kw=0.5,
        temperature=30.0,
    )
    assert source == "live_load_fallback"
    assert kw == 0.45


def test_the_heating_side_adds_only_the_excess_beyond_the_profile() -> None:
    entry = MagicMock()
    entry.options = {}
    entry.data = {CONF_WEATHER_ENTITY: "weather.home"}
    with patch("custom_components.localshift.learning.correlation.Store") as store:
        store.return_value = AsyncMock()
        correlation = WeatherCorrelation(MagicMock(), entry)
    for _ in range(24):
        correlation.learn_from_sample(7, 18.0, 1.0)
    for i in range(24):
        temp = 12.0 - (i % 6)  # 6 to 12 C, below the heating threshold
        correlation.learn_from_sample(7, temp, 1.0 + 0.1 * (16.0 - temp))
    forecaster = LoadForecaster(entry, weather_correlation=correlation)
    profile_kw = 1.6
    cold, source = forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={h: profile_kw for h in range(24)},
        slot_hour=7,
        current_hour=None,
        current_load_kw=0.0,
        temperature=4.0,
    )
    mild, _ = forecaster.estimate_hourly_consumption_kw(
        hourly_avg_kw={h: profile_kw for h in range(24)},
        slot_hour=7,
        current_hour=None,
        current_load_kw=0.0,
        temperature=18.0,
    )
    assert source == "weather_heating"
    assert cold > mild == profile_kw
