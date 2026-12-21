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
