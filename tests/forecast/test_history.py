"""Tests for HistoryFetcher helper methods extracted during complexity refactoring."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, AsyncMock, patch
from zoneinfo import ZoneInfo
import pytest

from custom_components.localshift.const import (
    CONF_AWAY_ENTITY,
    MIN_SAMPLES_PER_HOUR,
)
from custom_components.localshift.forecast.history import (
    HistoryFetcher,
)


@pytest.fixture
def history_fetcher():
    """Create a HistoryFetcher instance for testing."""
    hass = MagicMock()
    hass.config.time_zone = "Australia/Sydney"
    entry = MagicMock()
    entry.options = {}
    return HistoryFetcher(hass, entry)


def _day_type_split(fetcher, rows, local_tz):
    """Weekday/weekend split of `rows`, composed the way production does it."""
    return fetcher._derive_day_type_buckets(
        fetcher._separate_samples_by_weekday(rows, local_tz)
    )


class TestComputeHourlyAverages:
    """Tests for _compute_hourly_averages helper."""

    def test_single_hour_with_values(self, history_fetcher):
        """Compute average for a single hour with multiple values."""
        samples = {12: [1.0, 2.0, 3.0]}
        averages, counts = history_fetcher._compute_hourly_averages(samples)

        assert averages[12] == 2.0
        assert counts[12] == 3

    def test_multiple_hours(self, history_fetcher):
        """Compute averages for multiple hours."""
        samples = {10: [1.0, 2.0], 14: [5.0, 10.0, 15.0]}
        averages, counts = history_fetcher._compute_hourly_averages(samples)

        assert averages[10] == 1.5
        assert counts[10] == 2
        assert averages[14] == 10.0
        assert counts[14] == 3

    def test_empty_hour_skipped(self, history_fetcher):
        """Skip hours with empty value lists."""
        samples = {12: [1.0, 2.0], 14: []}
        averages, counts = history_fetcher._compute_hourly_averages(samples)

        assert 12 in averages
        assert 14 not in averages
        assert 14 not in counts

    def test_empty_samples(self, history_fetcher):
        """Handle empty samples dict."""
        samples = {}
        averages, counts = history_fetcher._compute_hourly_averages(samples)

        assert averages == {}
        assert counts == {}

    def test_single_value(self, history_fetcher):
        """Handle hour with single value."""
        samples = {8: [5.0]}
        averages, counts = history_fetcher._compute_hourly_averages(samples)

        assert averages[8] == 5.0
        assert counts[8] == 1


class TestComputeCombinedProfile:
    """Tests for _compute_combined_profile helper."""

    def test_combines_weekday_and_weekend(self, history_fetcher):
        """Combine weekday and weekend samples correctly."""
        weekday = {12: [1.0, 2.0]}
        weekend = {12: [3.0, 4.0]}

        avg, counts = history_fetcher._compute_combined_profile(weekday, weekend)

        assert avg[12] == 2.5
        assert counts[12] == 4

    def test_weekday_only(self, history_fetcher):
        """Handle weekday-only samples."""
        weekday = {10: [1.0, 2.0], 14: [5.0]}
        weekend = {}

        avg, counts = history_fetcher._compute_combined_profile(weekday, weekend)

        assert avg[10] == 1.5
        assert counts[10] == 2
        assert avg[14] == 5.0
        assert counts[14] == 1

    def test_weekend_only(self, history_fetcher):
        """Handle weekend-only samples."""
        weekday = {}
        weekend = {10: [3.0, 6.0]}

        avg, counts = history_fetcher._compute_combined_profile(weekday, weekend)

        assert avg[10] == 4.5
        assert counts[10] == 2

    def test_different_hours(self, history_fetcher):
        """Handle weekday and weekend having different hours."""
        weekday = {10: [1.0], 14: [2.0]}
        weekend = {10: [3.0], 18: [4.0]}

        avg, counts = history_fetcher._compute_combined_profile(weekday, weekend)

        assert avg[10] == 2.0
        assert counts[10] == 2
        assert avg[14] == 2.0
        assert counts[14] == 1
        assert avg[18] == 4.0
        assert counts[18] == 1

    def test_all_24_hours_present(self, history_fetcher):
        """Ensure all 24 hours are checked."""
        weekday = {0: [1.0], 23: [2.0]}
        weekend = {12: [3.0]}

        avg, counts = history_fetcher._compute_combined_profile(weekday, weekend)

        assert len(avg) == 3
        assert 0 in avg
        assert 12 in avg
        assert 23 in avg


class TestComputeHistoricalProfiles:
    """Tests for _compute_historical_profiles helper."""

    def test_basic_profile_computation(self, history_fetcher):
        """Compute profiles from statistics rows."""
        rows = [
            {"start": 1704067200, "mean": 1.5},
            {"start": 1704070800, "mean": 2.5},
        ]
        local_tz = MagicMock()

        result = history_fetcher._compute_historical_profiles(rows, local_tz)

        assert "combined_avg" in result
        assert "combined_counts" in result
        assert "weekday_avg" in result
        assert "weekend_avg" in result
        assert "weekday_counts" in result
        assert "weekend_counts" in result
        assert "profile_source" in result
        assert "baseline_avg" in result
        assert "baseline_counts" in result
        assert "hvac_avg" in result
        assert "hvac_counts" in result

    def test_empty_rows(self, history_fetcher):
        """Handle empty rows input."""
        rows = []
        local_tz = MagicMock()

        result = history_fetcher._compute_historical_profiles(rows, local_tz)

        assert result["combined_avg"] == {}
        assert result["combined_counts"] == {}
        assert result["profile_source"] == "combined_fallback"


class TestAsyncGetHistoricalHourlyAverages:
    """Tests for async_get_historical_hourly_verages method."""

    @pytest.mark.asyncio
    async def test_returns_cached_data(self, history_fetcher):
        """Return cached data when cache is valid."""
        history_fetcher._historical_load_cache = {10: 1.5, 12: 2.0}
        history_fetcher._historical_load_sample_counts = {10: 5, 12: 8}
        history_fetcher._historical_load_source = "statistics"
        from datetime import datetime
        from homeassistant.util import dt as dt_util

        history_fetcher._historical_load_cache_date = dt_util.now().strftime("%Y-%m-%d")

        result = await history_fetcher.async_get_historical_hourly_averages(
            "sensor.test"
        )

        assert result[0] == {10: 1.5, 12: 2.0}
        assert result[1] == {10: 5, 12: 8}
        assert result[2] == "statistics"

    @pytest.mark.asyncio
    async def test_fetches_new_data_when_cache_expired(self, history_fetcher):
        """Fetch new data when cache is expired."""
        history_fetcher._historical_load_cache_date = "2020-01-01"

        mock_result = {
            "combined_avg": {10: 1.5, 11: 2.0, 12: 2.5, 13: 3.0, 14: 2.8, 15: 2.2},
            "combined_counts": {10: 5, 11: 6, 12: 7, 13: 8, 14: 6, 15: 5},
            "weekday_avg": {10: 1.5},
            "weekend_avg": {10: 1.0},
            "weekday_counts": {10: 3},
            "weekend_counts": {10: 2},
            "profile_source": "weekday_weekend",
        }

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(return_value=mock_result)
            mock_get_instance.return_value = mock_recorder

            result = await history_fetcher.async_get_historical_hourly_averages(
                "sensor.test"
            )

            assert result[2] == "statistics"
            assert mock_get_instance.called


class TestFetchHistoricalDataSync:
    """Tests for _fetch_historical_data_sync method."""

    def test_returns_empty_on_import_failure(self, history_fetcher):
        """Return empty result when recorder import fails."""
        with patch.object(
            history_fetcher, "_import_recorder_statistics", return_value=None
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert result == history_fetcher._empty_result()

    def test_returns_empty_when_statistics_fn_unavailable(self, history_fetcher):
        """Return empty result when statistics function is unavailable."""
        mock_recorder = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=None),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert result == history_fetcher._empty_result()

    def test_returns_empty_on_statistics_error(self, history_fetcher):
        """Return empty result when statistics fetch errors."""
        mock_recorder = MagicMock()
        mock_fn = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=mock_fn),
            patch.object(
                history_fetcher,
                "_fetch_statistics_data",
                return_value={"error": "failed"},
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert result == history_fetcher._empty_result()


class TestImportRecorderStatistics:
    """Tests for _import_recorder_statistics method."""

    def test_returns_module_on_success(self, history_fetcher):
        """Return module when import succeeds."""
        result = history_fetcher._import_recorder_statistics()
        assert result is not None


class TestListStatisticIds:
    """Tests for _list_statistic_ids method."""

    def test_returns_list_on_success(self, history_fetcher):
        """Return list of statistic IDs."""
        mock_recorder = MagicMock()
        mock_recorder.list_statistic_ids = MagicMock(
            return_value=[{"statistic_id": "sensor.test"}]
        )

        result = history_fetcher._list_statistic_ids(mock_recorder)

        assert len(result) == 1
        assert result[0]["statistic_id"] == "sensor.test"

    def test_returns_empty_on_error(self, history_fetcher):
        """Return empty list on error."""
        mock_recorder = MagicMock()
        mock_recorder.list_statistic_ids = MagicMock(side_effect=Exception("error"))

        result = history_fetcher._list_statistic_ids(mock_recorder)

        assert result == []

    def test_returns_empty_when_not_callable(self, history_fetcher):
        """Return empty list when function is not callable."""
        mock_recorder = MagicMock()
        del mock_recorder.list_statistic_ids

        result = history_fetcher._list_statistic_ids(mock_recorder)

        assert result == []

    def test_returns_empty_when_not_list(self, history_fetcher):
        """Return empty list when result is not a list."""
        mock_recorder = MagicMock()
        mock_recorder.list_statistic_ids = MagicMock(return_value="not a list")

        result = history_fetcher._list_statistic_ids(mock_recorder)

        assert result == []

    def test_filters_non_dict_items(self, history_fetcher):
        """Filter out non-dict items from result."""
        mock_recorder = MagicMock()
        mock_recorder.list_statistic_ids = MagicMock(
            return_value=[{"statistic_id": "sensor.test"}, "invalid", 123]
        )

        result = history_fetcher._list_statistic_ids(mock_recorder)

        assert len(result) == 1
        assert result[0]["statistic_id"] == "sensor.test"


class TestGetStatisticsFn:
    """Tests for _get_statistics_fn method."""

    def test_returns_callable(self, history_fetcher):
        """Return callable function."""
        mock_recorder = MagicMock()
        mock_recorder.statistics_during_period = MagicMock()

        result = history_fetcher._get_statistics_fn(mock_recorder)

        assert result is not None

    def test_returns_none_when_not_callable(self, history_fetcher):
        """Return None when function is not callable."""
        mock_recorder = MagicMock()
        del mock_recorder.statistics_during_period

        result = history_fetcher._get_statistics_fn(mock_recorder)

        assert result is None


class TestFetchStatisticsData:
    """Tests for _fetch_statistics_data method."""

    def test_returns_rows_on_success(self, history_fetcher):
        """Return rows when statistics fetch succeeds."""
        mock_fn = MagicMock(
            return_value={
                "sensor.test": [
                    {"start": 1704067200, "mean": 1.5},
                    {"start": 1704070800, "mean": 2.5},
                ]
            }
        )

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "rows" in result
        assert len(result["rows"]) == 2

    def test_returns_error_on_exception(self, history_fetcher):
        """Return error result on exception."""
        mock_fn = MagicMock(side_effect=Exception("error"))

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_empty_data(self, history_fetcher):
        """Return error result when no data returned."""
        mock_fn = MagicMock(return_value={})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result


class TestResolveStatisticId:
    """Tests for _resolve_statistic_id method."""

    def test_returns_matching_id(self, history_fetcher):
        """Return matching statistic ID."""
        stat_ids = [
            {"statistic_id": "sensor.other"},
            {"statistic_id": "sensor.test"},
        ]

        result = history_fetcher._resolve_statistic_id("sensor.test", stat_ids)

        assert result == "sensor.test"

    def test_returns_entity_id_when_not_found(self, history_fetcher):
        """Return original entity ID when not found."""
        stat_ids = [{"statistic_id": "sensor.other"}]

        result = history_fetcher._resolve_statistic_id("sensor.test", stat_ids)

        assert result == "sensor.test"

    def test_handles_empty_list(self, history_fetcher):
        """Handle empty stat_ids list."""
        result = history_fetcher._resolve_statistic_id("sensor.test", [])

        assert result == "sensor.test"


class TestEmptyResult:
    """Tests for _empty_result method."""

    def test_returns_empty_structure(self, history_fetcher):
        """Return empty result structure."""
        result = history_fetcher._empty_result()

        assert result["combined_avg"] == {}
        assert result["combined_counts"] == {}
        assert result["weekday_avg"] == {}
        assert result["weekend_avg"] == {}
        assert result["profile_source"] == "unknown"


class TestAsyncGetRecentLoad1hr:
    """Tests for async_get_recent_load_1hr method."""

    @pytest.mark.asyncio
    async def test_returns_cached_value(self, history_fetcher):
        """Return cached value when cache is valid."""
        from datetime import datetime, timedelta
        from homeassistant.util import dt as dt_util

        history_fetcher._recent_load_1hr_kw = 2.5
        history_fetcher._recent_load_cache_time = dt_util.now()

        result = await history_fetcher.async_get_recent_load_1hr("sensor.test")

        assert result == 2.5

    @pytest.mark.asyncio
    async def test_fetches_new_value(self, history_fetcher):
        """Fetch new value when cache is expired."""
        from datetime import datetime

        mock_result = {
            "recent_avg_kw": 3.5,
            "samples": 10,
            "statistic_id": "sensor.test",
            "error": "",
        }

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(return_value=mock_result)
            mock_get_instance.return_value = mock_recorder

            result = await history_fetcher.async_get_recent_load_1hr("sensor.test")

            assert result == 3.5
            assert history_fetcher._recent_load_1hr_samples == 10

    @pytest.mark.asyncio
    async def test_handles_exception(self, history_fetcher):
        """Handle exception during fetch."""
        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(
                side_effect=Exception("error")
            )
            mock_get_instance.return_value = mock_recorder

            result = await history_fetcher.async_get_recent_load_1hr("sensor.test")

            assert result == 0.0
            assert history_fetcher._recent_load_1hr_last_error == "error"


class TestFetchRecentLoadSync:
    """Tests for _fetch_recent_load_sync method."""

    def test_returns_error_on_import_failure(self, history_fetcher):
        """Return error when recorder import fails."""
        from datetime import datetime

        with patch.object(
            history_fetcher, "_import_recorder_statistics", return_value=None
        ):
            result = history_fetcher._fetch_recent_load_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert "error" in result

    def test_returns_error_on_statistics_fn_unavailable(self, history_fetcher):
        """Return error when statistics function is unavailable."""
        from datetime import datetime

        mock_recorder = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=None),
        ):
            result = history_fetcher._fetch_recent_load_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert "error" in result

    def test_returns_error_on_statistics_error(self, history_fetcher):
        """Return error when statistics fetch fails."""
        from datetime import datetime

        mock_recorder = MagicMock()
        mock_fn = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=mock_fn),
            patch.object(
                history_fetcher,
                "_fetch_statistics_data",
                return_value={"error": "failed"},
            ),
        ):
            result = history_fetcher._fetch_recent_load_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert "error" in result

    def test_returns_average_on_success(self, history_fetcher):
        """Return average on successful fetch."""
        from datetime import datetime

        mock_recorder = MagicMock()
        mock_fn = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=mock_fn),
            patch.object(
                history_fetcher,
                "_fetch_statistics_data",
                return_value={"rows": [{"mean": 2.5}]},
            ),
        ):
            result = history_fetcher._fetch_recent_load_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert result["recent_avg_kw"] == 2.5


class TestComputeRecentAverage:
    """Tests for _compute_recent_average method."""

    def test_computes_average(self, history_fetcher):
        """Compute average from rows."""
        data = {"rows": [{"mean": 1.0}, {"mean": 2.0}, {"mean": 3.0}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert result["recent_avg_kw"] == 2.0
        assert result["samples"] == 3

    def test_skips_none_values(self, history_fetcher):
        """Skip None mean values."""
        data = {"rows": [{"mean": 1.0}, {"mean": None}, {"mean": 3.0}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert result["recent_avg_kw"] == 2.0
        assert result["samples"] == 2

    def test_skips_unknown_values(self, history_fetcher):
        """Skip 'unknown' mean values."""
        data = {"rows": [{"mean": 1.0}, {"mean": "unknown"}, {"mean": 3.0}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert result["recent_avg_kw"] == 2.0

    def test_skips_unavailable_values(self, history_fetcher):
        """Skip 'unavailable' mean values."""
        data = {"rows": [{"mean": 1.0}, {"mean": "unavailable"}, {"mean": 3.0}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert result["recent_avg_kw"] == 2.0

    def test_skips_non_dict_rows(self, history_fetcher):
        """Skip non-dict rows."""
        data = {"rows": [{"mean": 1.0}, "invalid", {"mean": 3.0}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert result["recent_avg_kw"] == 2.0

    def test_returns_error_on_no_numeric_values(self, history_fetcher):
        """Return error when no numeric values."""
        data = {"rows": [{"mean": None}, {"mean": "unknown"}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert "error" in result

    def test_handles_empty_rows(self, history_fetcher):
        """Handle empty rows."""
        data = {"rows": []}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert "error" in result

    def test_handles_invalid_float_conversion(self, history_fetcher):
        """Handle values that can't convert to float."""
        data = {"rows": [{"mean": "not a number"}]}

        result = history_fetcher._compute_recent_average(data, "sensor.test")

        assert "error" in result

    def test_short_window_median_attenuates_spike(self, history_fetcher):
        """Spike in the most-recent row inflates 1hr avg but median stays at middle value."""
        data = {
            "rows": [
                {"start": 100, "mean": 2.4},
                {"start": 200, "mean": 2.6},
                {"start": 300, "mean": 20.6},
            ]
        }
        result = history_fetcher._compute_recent_average(data, "sensor.test")
        assert result["recent_load_short_kw"] == pytest.approx(2.6)
        assert result["recent_avg_kw"] == pytest.approx((2.4 + 2.6 + 20.6) / 3)

    def test_short_window_takes_trailing_k_by_start(self, history_fetcher):
        """With 5 out-of-order rows, median is taken from the 3 largest-start rows."""
        data = {
            "rows": [
                {"start": 500, "mean": 5.0},
                {"start": 100, "mean": 1.0},
                {"start": 400, "mean": 4.0},
                {"start": 300, "mean": 3.0},
                {"start": 200, "mean": 2.0},
            ]
        }
        result = history_fetcher._compute_recent_average(data, "sensor.test")
        # trailing 3 by start: 300->3.0, 400->4.0, 500->5.0; median=4.0
        assert result["recent_load_short_kw"] == pytest.approx(4.0)

    def test_short_window_fewer_than_k_rows(self, history_fetcher):
        """With only 2 rows, median of those 2 rows is returned."""
        data = {
            "rows": [
                {"start": 100, "mean": 2.0},
                {"start": 200, "mean": 4.0},
            ]
        }
        result = history_fetcher._compute_recent_average(data, "sensor.test")
        assert result["recent_load_short_kw"] == pytest.approx(3.0)

    def test_short_window_missing_start_uses_source_order(self, history_fetcher):
        """Rows without a start key sort to the end; median uses last 3 in source order."""
        data = {
            "rows": [
                {"mean": 1.0},
                {"mean": 2.0},
                {"mean": 3.0},
                {"mean": 4.0},
                {"mean": 5.0},
            ]
        }
        result = history_fetcher._compute_recent_average(data, "sensor.test")
        # All no-start rows; stable sort → source order preserved; last 3: 3.0, 4.0, 5.0
        assert result["recent_load_short_kw"] == pytest.approx(4.0)

    def test_short_window_zero_when_no_values(self, history_fetcher):
        """When no numeric values exist the short-window key is 0.0 (from error result)."""
        data = {"rows": [{"mean": None}]}
        result = history_fetcher._compute_recent_average(data, "sensor.test")
        assert result.get("recent_load_short_kw") == 0.0


class TestFetchStatisticsDataEdgeCases:
    """Tests for _fetch_statistics_data edge cases."""

    def test_returns_error_on_non_dict_return(self, history_fetcher):
        """Return error when statistics returns non-dict."""
        from datetime import datetime

        mock_fn = MagicMock(return_value="not a dict")

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_empty_data(self, history_fetcher):
        """Return error when statistics data is empty."""
        from datetime import datetime

        mock_fn = MagicMock(return_value={})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_entity_not_in_data(self, history_fetcher):
        """Return error when entity not in data."""
        from datetime import datetime

        mock_fn = MagicMock(return_value={"sensor.other": []})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_empty_rows(self, history_fetcher):
        """Return error when rows are empty."""
        from datetime import datetime

        mock_fn = MagicMock(return_value={"sensor.test": []})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_non_list_rows(self, history_fetcher):
        """Return error when rows is not a list."""
        from datetime import datetime

        mock_fn = MagicMock(return_value={"sensor.test": "not a list"})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result

    def test_returns_error_on_no_dict_rows(self, history_fetcher):
        """Return error when no valid dict rows."""
        from datetime import datetime

        mock_fn = MagicMock(return_value={"sensor.test": ["invalid", 123]})

        result = history_fetcher._fetch_statistics_data(
            mock_fn, "sensor.test", datetime(2024, 1, 1), datetime(2024, 1, 15)
        )

        assert "error" in result


class TestGetWeekdayWeekendProfiles:
    """Tests for get_weekday_profile, get_weekend_profile, get_profile_source."""

    def test_get_weekday_profile(self, history_fetcher):
        """Get weekday profile data."""
        history_fetcher._weekday_hourly_avg_kw = {10: 1.5, 14: 2.0}
        history_fetcher._weekday_sample_counts = {10: 5, 14: 8}

        avg, counts = history_fetcher.get_weekday_profile()

        assert avg == {10: 1.5, 14: 2.0}
        assert counts == {10: 5, 14: 8}

    def test_get_weekend_profile(self, history_fetcher):
        """Get weekend profile data."""
        history_fetcher._weekend_hourly_avg_kw = {10: 1.0}
        history_fetcher._weekend_sample_counts = {10: 3}

        avg, counts = history_fetcher.get_weekend_profile()

        assert avg == {10: 1.0}
        assert counts == {10: 3}

    def test_get_profile_source(self, history_fetcher):
        """Get profile source."""
        history_fetcher._profile_source = "weekday_weekend"
        assert history_fetcher.get_profile_source() == "weekday_weekend"

    def test_get_cached_hourly_averages(self, history_fetcher):
        """Get cached hourly averages."""
        history_fetcher._historical_load_cache = {10: 1.5}
        assert history_fetcher.get_cached_hourly_averages() == {10: 1.5}

    def test_clear_historical_cache(self, history_fetcher):
        """Clear historical cache."""
        history_fetcher._historical_load_cache = {10: 1.5}
        history_fetcher._historical_load_cache_date = "2024-01-01"

        history_fetcher.clear_historical_cache()

        assert history_fetcher._historical_load_cache == {}
        assert history_fetcher._historical_load_cache_date == ""


class TestDetermineProfileSource:
    """Tests for _determine_profile_source method."""

    def test_returns_weekday_weekend_when_sufficient(self, history_fetcher):
        """Return weekday_weekend when sufficient samples."""
        weekday_counts = {i: 10 for i in range(24)}
        weekend_counts = {i: 10 for i in range(24)}

        result = history_fetcher._determine_profile_source(
            weekday_counts, weekend_counts
        )

        assert result == "weekday_weekend"

    def test_returns_combined_when_insufficient_weekday(self, history_fetcher):
        """Return combined_fallback when weekday insufficient."""
        weekday_counts = {i: 2 for i in range(24)}
        weekend_counts = {i: 10 for i in range(24)}

        result = history_fetcher._determine_profile_source(
            weekday_counts, weekend_counts
        )

        assert result == "combined_fallback"

    def test_returns_combined_when_insufficient_weekend(self, history_fetcher):
        """Return combined_fallback when weekend insufficient."""
        weekday_counts = {i: 10 for i in range(24)}
        weekend_counts = {i: 2 for i in range(24)}

        result = history_fetcher._determine_profile_source(
            weekday_counts, weekend_counts
        )

        assert result == "combined_fallback"


class TestCalculateBaselineProfile:
    """Tests for calculate_baseline_profile method."""

    def test_calculates_baseline(self, history_fetcher):
        """Calculate baseline from samples."""
        non_hvac_samples = {10: [1.0, 2.0, 3.0, 4.0, 5.0]}

        result = history_fetcher.calculate_baseline_profile(non_hvac_samples)

        assert 10 in result

    def test_handles_empty_samples(self, history_fetcher):
        """Handle empty samples dict."""
        result = history_fetcher.calculate_baseline_profile({})

        assert result == {}


class TestSeparateSamplesByDayType:
    """Tests for the weekday/weekend split of statistics rows."""

    def test_separates_weekday_weekend(self, history_fetcher):
        """Separate samples into weekday and weekend."""
        from datetime import datetime, timezone

        rows = [
            {"start": 1704067200, "mean": 1.5},
            {"start": 1704153600, "mean": 2.5},
        ]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert isinstance(weekday, dict)
        assert isinstance(weekend, dict)

    def test_handles_non_dict_row(self, history_fetcher):
        """Skip rows that are not dicts."""
        from datetime import timezone

        rows = ["not a dict", {"start": 1704067200, "mean": 1.5}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert len(weekday[0]) == 0 or len(weekday[0]) == 1

    def test_handles_datetime_start(self, history_fetcher):
        """Handle datetime start values."""
        from datetime import datetime, timezone

        rows = [
            {"start": datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc), "mean": 1.5}
        ]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert len(weekday[12]) == 1 or len(weekend[12]) == 1

    def test_handles_string_start(self, history_fetcher):
        """Handle string start values."""
        from datetime import timezone

        rows = [{"start": "2024-01-01T12:00:00+00:00", "mean": 1.5}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert len(weekday[12]) == 1 or len(weekend[12]) == 1

    def test_handles_invalid_start(self, history_fetcher):
        """Skip rows with invalid start values."""
        from datetime import timezone

        rows = [{"start": "invalid", "mean": 1.5}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert all(len(v) == 0 for v in weekday.values())

    def test_handles_none_mean(self, history_fetcher):
        """Skip rows with None mean."""
        from datetime import timezone

        rows = [{"start": 1704067200, "mean": None}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert all(len(v) == 0 for v in weekday.values())

    def test_handles_unknown_mean(self, history_fetcher):
        """Skip rows with unknown mean."""
        from datetime import timezone

        rows = [{"start": 1704067200, "mean": "unknown"}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert all(len(v) == 0 for v in weekday.values())

    def test_handles_invalid_mean_type(self, history_fetcher):
        """Skip rows with invalid mean type."""
        from datetime import timezone

        rows = [{"start": 1704067200, "mean": "not-a-number"}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        assert all(len(v) == 0 for v in weekday.values())


class TestSeparateHvacLoad:
    """Tests for _separate_hvac_load method."""

    def test_separates_without_climate_states(self, history_fetcher):
        """Separate load without climate states."""
        weekday = {h: [] for h in range(24)}
        weekend = {h: [] for h in range(24)}
        weekday[10] = [1.0, 2.0]
        weekend[10] = [3.0]

        non_hvac, hvac = history_fetcher._separate_hvac_load(weekday, weekend, None)

        assert non_hvac[10] == [1.0, 2.0, 3.0]
        assert 10 not in hvac

    def test_separates_with_hvac_active(self, history_fetcher):
        """Separate load with HVAC active climate states."""
        weekday = {h: [] for h in range(24)}
        weekend = {h: [] for h in range(24)}
        weekday[10] = [1.0, 2.0]
        weekend[10] = [3.0]
        climate_states = {"climate.test": {"hvac_action": "cooling"}}

        non_hvac, hvac = history_fetcher._separate_hvac_load(
            weekday, weekend, climate_states
        )

        assert 10 not in non_hvac
        assert hvac[10] == [1.0, 2.0, 3.0]


class TestFetchHistoricalDataSyncHappyPath:
    """Tests for _fetch_historical_data_sync happy path."""

    def test_returns_profiles_with_valid_data(self, history_fetcher):
        """Return computed profiles with valid statistics data."""
        mock_recorder = MagicMock()
        mock_fn = MagicMock()

        with (
            patch.object(
                history_fetcher,
                "_import_recorder_statistics",
                return_value=mock_recorder,
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(history_fetcher, "_get_statistics_fn", return_value=mock_fn),
            patch.object(
                history_fetcher,
                "_fetch_statistics_data",
                return_value={"rows": [{"start": 1704067200, "mean": 1.5}]},
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2024, 1, 15, 12, 0, 0)
            )

            assert "combined_avg" in result
            assert "weekday_avg" in result
            assert "weekend_avg" in result


class TestHistoryWindowStart:
    """Issue #1006: the window must hold a whole number of hourly rows."""

    def test_window_start_is_floored_to_the_hour(self, history_fetcher):
        """A fetch at 00:01:30 must still include the row that starts 28 days
        ago at 00:00 — otherwise the current hour's cell for today's
        day-of-week is structurally one sample short on every fetch."""
        now = datetime(2026, 10, 10, 0, 1, 30, tzinfo=UTC)

        with (
            patch.object(
                history_fetcher, "_import_recorder_statistics", return_value=MagicMock()
            ),
            patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
            patch.object(
                history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
            ),
            patch.object(
                history_fetcher, "_get_statistics_fn", return_value=MagicMock()
            ),
            patch.object(
                history_fetcher, "_fetch_statistics_data", return_value={"rows": []}
            ) as mock_fetch,
        ):
            history_fetcher._fetch_historical_data_sync("sensor.test", now)

        start_time = mock_fetch.call_args.args[2]
        assert start_time == datetime(2026, 9, 12, 0, 0, 0, tzinfo=UTC)


class TestAsyncGetHistoricalHourlyAveragesInsufficientData:
    """Tests for insufficient data fallback."""

    @pytest.mark.asyncio
    async def test_insufficient_data_sets_fallback_source(self, history_fetcher):
        """Set fallback source when less than 6 hours of data."""
        history_fetcher._historical_load_cache_date = "2020-01-01"

        mock_result = {
            "combined_avg": {10: 1.5, 11: 2.0},
            "combined_counts": {10: 5, 11: 6},
            "weekday_avg": {},
            "weekend_avg": {},
            "weekday_counts": {},
            "weekend_counts": {},
            "profile_source": "combined_fallback",
        }

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(return_value=mock_result)
            mock_get_instance.return_value = mock_recorder

            result = await history_fetcher.async_get_historical_hourly_averages(
                "sensor.test"
            )

            assert result[2] == "live_load_fallback"
            assert history_fetcher._profile_source == "live_load_fallback"


class TestSeparateSamplesWeekend:
    """Tests for weekend data handling in the weekday/weekend split."""

    def test_handles_weekend_date(self, history_fetcher):
        """Handle weekend dates correctly - covers line 408."""
        from datetime import timezone

        rows = [{"start": 1704585600, "mean": 2.0}]
        local_tz = timezone.utc

        weekday, weekend = _day_type_split(history_fetcher, rows, local_tz)

        has_weekend_data = any(len(v) > 0 for v in weekend.values())
        assert has_weekend_data


class TestCalculateBaselineEmptyValues:
    """Tests for empty values handling in calculate_baseline_profile."""

    def test_handles_empty_values_list(self, history_fetcher):
        """Handle empty values list - covers line 497."""
        non_hvac_samples = {10: []}

        result = history_fetcher.calculate_baseline_profile(non_hvac_samples)

        assert result[10] == 0.0


class TestResolveStatisticIdNonDict:
    """Tests for non-dict handling in _resolve_statistic_id."""

    def test_handles_non_dict_stat_id(self, history_fetcher):
        """Handle non-dict items in stat_ids - covers line 564."""
        stat_ids = ["not a dict", {"statistic_id": "sensor.test"}]

        result = history_fetcher._resolve_statistic_id("sensor.test", stat_ids)

        assert result == "sensor.test"


class TestSeparateHvacLoadActions:
    """Tests for different HVAC actions."""

    def test_handles_heating_action(self, history_fetcher):
        """Handle heating HVAC action."""
        weekday = {h: [] for h in range(24)}
        weekend = {h: [] for h in range(24)}
        weekday[10] = [1.0]
        climate_states = {"climate.test": {"hvac_action": "heating"}}

        non_hvac, hvac = history_fetcher._separate_hvac_load(
            weekday, weekend, climate_states
        )

        assert hvac[10] == [1.0]

    def test_handles_drying_action(self, history_fetcher):
        """Handle drying HVAC action."""
        weekday = {h: [] for h in range(24)}
        weekend = {h: [] for h in range(24)}
        weekday[10] = [1.0]
        climate_states = {"climate.test": {"hvac_action": "drying"}}

        non_hvac, hvac = history_fetcher._separate_hvac_load(
            weekday, weekend, climate_states
        )

        assert hvac[10] == [1.0]

    def test_handles_off_action(self, history_fetcher):
        """Handle off HVAC action - no HVAC load."""
        weekday = {h: [] for h in range(24)}
        weekend = {h: [] for h in range(24)}
        weekday[10] = [1.0]
        climate_states = {"climate.test": {"hvac_action": "off"}}

        non_hvac, hvac = history_fetcher._separate_hvac_load(
            weekday, weekend, climate_states
        )

        assert non_hvac[10] == [1.0]
        assert 10 not in hvac


class TestSeparateSamplesByWeekday:
    """Tests for _separate_samples_by_weekday (Issue #679: 7-bucket profiles).

    1704067200 = 2024-01-01T00:00:00Z, a Monday (day_of_week=0).
    1704585600 = 2024-01-07T00:00:00Z, a Sunday (day_of_week=6).
    """

    def test_all_seven_days_always_present(self, history_fetcher):
        """Every day-of-week key (0-6) is present even with no rows at all."""
        from datetime import timezone

        by_weekday = history_fetcher._separate_samples_by_weekday([], timezone.utc)

        assert set(by_weekday.keys()) == set(range(7))
        for day_samples in by_weekday.values():
            assert set(day_samples.keys()) == set(range(24))
            assert all(v == [] for v in day_samples.values())

    def test_monday_row_lands_in_bucket_zero_only(self, history_fetcher):
        """A known Monday row lands in bucket 0 and nowhere else."""
        from datetime import timezone

        rows = [{"start": 1704067200, "mean": 1.5}]
        by_weekday = history_fetcher._separate_samples_by_weekday(rows, timezone.utc)

        assert by_weekday[0][0] == [1.5]
        for day_of_week in range(1, 7):
            assert all(v == [] for v in by_weekday[day_of_week].values())

    def test_sunday_row_lands_in_bucket_six_only(self, history_fetcher):
        """A known Sunday row lands in bucket 6 and nowhere else."""
        from datetime import timezone

        rows = [{"start": 1704585600, "mean": 2.0}]
        by_weekday = history_fetcher._separate_samples_by_weekday(rows, timezone.utc)

        assert by_weekday[6][0] == [2.0]
        for day_of_week in range(6):
            assert all(v == [] for v in by_weekday[day_of_week].values())

    def test_rows_across_all_seven_days_populate_all_buckets(self, history_fetcher):
        """Rows spanning a full week populate all 7 day-of-week buckets."""
        from datetime import timezone

        # 1704067200 = Monday 2024-01-01; one row per day for a week.
        rows = [
            {"start": 1704067200 + day * 86400, "mean": float(day)} for day in range(7)
        ]
        by_weekday = history_fetcher._separate_samples_by_weekday(rows, timezone.utc)

        for day_of_week in range(7):
            assert by_weekday[day_of_week][0] == [float(day_of_week)]

    def test_absent_day_yields_empty_bucket_not_keyerror(self, history_fetcher):
        """A day-of-week absent from rows still returns an (empty) entry."""
        from datetime import timezone

        rows = [{"start": 1704067200, "mean": 1.5}]  # Monday only
        by_weekday = history_fetcher._separate_samples_by_weekday(rows, timezone.utc)

        # Tuesday (1) had no rows -- must be present and empty, not missing.
        assert 1 in by_weekday
        assert by_weekday[1][0] == []

    def test_skips_non_dict_and_invalid_rows(self, history_fetcher):
        """Malformed rows are skipped, not raised on (mirrors day-type parser)."""
        from datetime import timezone

        rows = [
            "not a dict",
            {"start": "invalid", "mean": 1.5},
            {"start": 1704067200, "mean": "unknown"},
            {"start": 1704067200, "mean": 1.5},  # the only valid row
        ]
        by_weekday = history_fetcher._separate_samples_by_weekday(rows, timezone.utc)

        assert by_weekday[0][0] == [1.5]

    def test_derived_day_type_matches_pre_change_two_bucket_split(
        self, history_fetcher
    ):
        """Regression guard: the weekday/weekend split derived from
        _separate_samples_by_weekday matches the old two-bucket parser."""
        from datetime import timezone

        rows = [
            {"start": 1704067200, "mean": 1.0},  # Monday
            {"start": 1704585600, "mean": 2.0},  # Sunday
            {"start": 1704067200 + 3600, "mean": 3.0},  # Monday, hour 1
        ]
        weekday, weekend = _day_type_split(history_fetcher, rows, timezone.utc)

        assert weekday[0] == [1.0]
        assert weekday[1] == [3.0]
        assert weekend[0] == [2.0]


class TestComputeDailyProfiles:
    """Tests for _compute_daily_profiles (Issue #679)."""

    def test_computes_average_and_count_per_day(self, history_fetcher):
        """Averages and counts are computed independently per day-of-week."""
        by_weekday = {dow: {h: [] for h in range(24)} for dow in range(7)}
        by_weekday[0][10] = [1.0, 3.0]  # Monday, hour 10 -> avg 2.0, count 2
        by_weekday[6][10] = [5.0]  # Sunday, hour 10 -> avg 5.0, count 1

        daily_avg, daily_counts = history_fetcher._compute_daily_profiles(by_weekday)

        assert daily_avg[0][10] == 2.0
        assert daily_counts[0][10] == 2
        assert daily_avg[6][10] == 5.0
        assert daily_counts[6][10] == 1
        # An hour with no samples is omitted, not zero-filled.
        assert 11 not in daily_avg[0]

    def test_empty_input_yields_all_days_with_no_hours(self, history_fetcher):
        """A day-of-week with no samples anywhere yields an empty (not missing) dict."""
        by_weekday = {dow: {h: [] for h in range(24)} for dow in range(7)}

        daily_avg, daily_counts = history_fetcher._compute_daily_profiles(by_weekday)

        assert set(daily_avg.keys()) == set(range(7))
        assert daily_avg[3] == {}
        assert daily_counts[3] == {}


class TestDailyProfileCacheLifecycle:
    """Issue #679: 7-bucket profiles share the combined profile's cache lifecycle."""

    def test_empty_result_includes_daily_keys(self, history_fetcher):
        """_empty_result carries daily_avg/daily_counts so callers never KeyError."""
        result = history_fetcher._empty_result()

        assert result["daily_avg"] == {}
        assert result["daily_counts"] == {}

    @pytest.mark.asyncio
    async def test_daily_profiles_populated_on_fetch(
        self, history_fetcher, monkeypatch
    ):
        """A fresh fetch stores daily_avg/daily_counts, retrievable via get_daily_profiles."""
        monkeypatch.setattr(
            "custom_components.localshift.forecast.history.LOAD_DAY_BUCKETS_ENABLED",
            True,
        )
        history_fetcher._historical_load_cache_date = "2020-01-01"

        mock_result = {
            "combined_avg": {h: 1.0 for h in range(10)},
            "combined_counts": {h: 5 for h in range(10)},
            "weekday_avg": {10: 1.5},
            "weekend_avg": {10: 1.0},
            "weekday_counts": {10: 3},
            "weekend_counts": {10: 2},
            "daily_avg": {0: {10: 2.0}, 6: {10: 5.0}},
            "daily_counts": {0: {10: 4}, 6: {10: 1}},
            "profile_source": "weekday_weekend",
        }

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(return_value=mock_result)
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        daily_avg, daily_counts = history_fetcher.get_daily_profiles()
        assert daily_avg[0][10] == 2.0
        assert daily_counts[6][10] == 1

    @pytest.mark.asyncio
    async def test_same_day_second_call_does_not_refetch(self, history_fetcher):
        """A same-day second call is served from cache; daily profiles unchanged."""
        from homeassistant.util import dt as dt_util

        today_str = dt_util.now().strftime("%Y-%m-%d")
        history_fetcher._historical_load_cache = {10: 1.5}
        history_fetcher._historical_load_sample_counts = {10: 5}
        history_fetcher._historical_load_cache_date = today_str
        history_fetcher._daily_hourly_avg_kw = {0: {10: 9.9}}
        history_fetcher._daily_sample_counts = {0: {10: 4}}

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            await history_fetcher.async_get_historical_hourly_averages("sensor.test")
            # A cache hit must not touch the recorder at all.
            mock_get_instance.assert_not_called()

        daily_avg, _ = history_fetcher.get_daily_profiles()
        assert daily_avg[0][10] == 9.9

    def test_clear_historical_cache_clears_daily_profiles(self, history_fetcher):
        """clear_historical_cache() resets the 7-bucket profiles too."""
        history_fetcher._daily_hourly_avg_kw = {0: {10: 2.0}}
        history_fetcher._daily_sample_counts = {0: {10: 4}}

        history_fetcher.clear_historical_cache()

        daily_avg, daily_counts = history_fetcher.get_daily_profiles()
        assert daily_avg == {}
        assert daily_counts == {}

    def test_get_daily_profiles_default_empty(self, history_fetcher):
        """A freshly constructed fetcher has no daily profiles yet."""
        daily_avg, daily_counts = history_fetcher.get_daily_profiles()

        assert daily_avg == {}
        assert daily_counts == {}


# =============================================================================
# H. AWAY MASKING (docs/holiday-away/plan.md "What to build" item 3)
# =============================================================================


@contextmanager
def _stub_recorder_pipeline(history_fetcher, rows):
    """Patch the recorder plumbing so _fetch_historical_data_sync runs for
    real on the given rows (only the row-fetching parts are stubbed)."""
    mock_recorder = MagicMock()
    mock_fn = MagicMock()
    with (
        patch.object(
            history_fetcher, "_import_recorder_statistics", return_value=mock_recorder
        ),
        patch.object(history_fetcher, "_list_statistic_ids", return_value=[]),
        patch.object(
            history_fetcher, "_resolve_statistic_id", return_value="sensor.test"
        ),
        patch.object(history_fetcher, "_get_statistics_fn", return_value=mock_fn),
        patch.object(
            history_fetcher,
            "_fetch_statistics_data",
            return_value={"rows": rows, "statistic_id": "sensor.test"},
        ),
    ):
        yield


class TestAwayMasking:
    """Tests for away-hour masking of the 28-day consumption profile."""

    def test_unset_leaves_rows_unchanged_and_never_fetches(self, history_fetcher):
        """No away entity: rows pass through untouched, no recorder call for it."""
        rows = [
            {"start": datetime(2026, 7, 6, 8, 0, tzinfo=UTC), "mean": 1.0},
            {"start": datetime(2026, 7, 7, 8, 0, tzinfo=UTC), "mean": 1.0},
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync"
            ) as mock_fetch,
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
            )

        mock_fetch.assert_not_called()
        assert result["away_masked_hours"] == 0
        assert result["combined_avg"][8] == 1.0
        assert result["combined_counts"][8] == 2

    def test_away_rows_dropped_counts_fall_by_exactly_two(self, history_fetcher):
        """Two away rows at the same hour are dropped; the average becomes home-only."""
        # Mon-Fri (all weekdays) at 08:00 UTC (this test env's default tz is UTC, so as_local is a no-op).
        rows = [
            {"start": datetime(2026, 7, 6, 8, 0, tzinfo=UTC), "mean": 1.0},  # Mon
            {"start": datetime(2026, 7, 7, 8, 0, tzinfo=UTC), "mean": 1.0},  # Tue
            {"start": datetime(2026, 7, 8, 8, 0, tzinfo=UTC), "mean": 0.4},  # Wed away
            {"start": datetime(2026, 7, 9, 8, 0, tzinfo=UTC), "mean": 0.4},  # Thu away
            {"start": datetime(2026, 7, 10, 8, 0, tzinfo=UTC), "mean": 1.0},  # Fri
        ]
        intervals = [
            (
                datetime(2026, 7, 8, 8, 0, tzinfo=UTC),
                datetime(2026, 7, 8, 9, 0, tzinfo=UTC),
            ),
            (
                datetime(2026, 7, 9, 8, 0, tzinfo=UTC),
                datetime(2026, 7, 9, 9, 0, tzinfo=UTC),
            ),
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result["away_masked_hours"] == 2
        assert result["combined_avg"][8] == pytest.approx(1.0)
        assert result["combined_counts"][8] == 3
        assert result["weekday_avg"][8] == pytest.approx(1.0)
        assert result["weekday_counts"][8] == 3

    def test_partial_hour_overlap_masks_the_hour(self, history_fetcher):
        """An away interval covering only part of the hour still masks the whole row."""
        rows = [{"start": datetime(2026, 7, 8, 8, 0, tzinfo=UTC), "mean": 0.4}]
        # Only 15 minutes of the 08:00-09:00 UTC hour is "away".
        intervals = [
            (
                datetime(2026, 7, 8, 8, 40, tzinfo=UTC),
                datetime(2026, 7, 8, 8, 55, tzinfo=UTC),
            )
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result["away_masked_hours"] == 1
        assert result["combined_avg"] == {}

    def test_fetch_helper_called_with_28_day_window(self, history_fetcher):
        """fetch_away_intervals_sync is called with (hass, entity, now-28d, now)."""
        now = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)

        with (
            _stub_recorder_pipeline(history_fetcher, []),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=[],
            ) as mock_fetch,
        ):
            history_fetcher._fetch_historical_data_sync(
                "sensor.test", now, away_entity_id="input_boolean.holiday_mode"
            )

        mock_fetch.assert_called_once_with(
            history_fetcher.hass,
            "input_boolean.holiday_mode",
            now - timedelta(days=28),
            now,
        )

    @pytest.mark.asyncio
    async def test_masked_count_stored_and_reported(self, history_fetcher):
        """The masked count flows from the sync fetch into get_away_masked_hours()."""
        # 6 rows on the away day (masked) + 6 rows on another day (kept), so
        # the post-mask profile still has >=6 hours and hits the success
        # branch that stamps away_masked_hours.
        rows = [
            {"start": datetime(2026, 7, 6, h, 0, tzinfo=UTC), "mean": 1.0 + h * 0.1}
            for h in range(6)
        ] + [
            {"start": datetime(2026, 7, 7, h, 0, tzinfo=UTC), "mean": 1.0 + h * 0.1}
            for h in range(6)
        ]
        intervals = [
            (
                datetime(2026, 7, 6, 0, 0, tzinfo=UTC),
                datetime(2026, 7, 7, 0, 0, tzinfo=UTC),
            )
        ]
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.holiday_mode"}

        async def _run_sync_job(fn, *args):
            return fn(*args)

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
            patch(
                "homeassistant.components.recorder.get_instance"
            ) as mock_get_instance,
        ):
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(side_effect=_run_sync_job)
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        assert history_fetcher.get_away_masked_hours() == 6

    @pytest.mark.asyncio
    async def test_same_entity_same_day_uses_cache(self, history_fetcher):
        """The same away entity on the same day is served from cache."""
        from homeassistant.util import dt as dt_util

        today_str = dt_util.now().strftime("%Y-%m-%d")
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.holiday_mode"}
        history_fetcher._historical_load_cache = {10: 1.5}
        history_fetcher._historical_load_sample_counts = {10: 5}
        history_fetcher._historical_load_cache_date = today_str
        history_fetcher._historical_load_cache_away_entity = (
            "input_boolean.holiday_mode"
        )

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

            mock_get_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_changed_entity_refetches(self, history_fetcher):
        """Changing the away entity on the same day forces a refetch."""
        from homeassistant.util import dt as dt_util

        today_str = dt_util.now().strftime("%Y-%m-%d")
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.new_away"}
        history_fetcher._historical_load_cache = {10: 1.5}
        history_fetcher._historical_load_sample_counts = {10: 5}
        history_fetcher._historical_load_cache_date = today_str
        history_fetcher._historical_load_cache_away_entity = "input_boolean.old_away"

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(
                return_value=history_fetcher._empty_result()
            )
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

            mock_get_instance.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleared_entity_refetches(self, history_fetcher):
        """Clearing the away entity on the same day forces a refetch."""
        from homeassistant.util import dt as dt_util

        today_str = dt_util.now().strftime("%Y-%m-%d")
        history_fetcher.entry.options = {}
        history_fetcher._historical_load_cache = {10: 1.5}
        history_fetcher._historical_load_sample_counts = {10: 5}
        history_fetcher._historical_load_cache_date = today_str
        history_fetcher._historical_load_cache_away_entity = "input_boolean.old_away"

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(
                return_value=history_fetcher._empty_result()
            )
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

            mock_get_instance.assert_called_once()

    def test_clear_historical_cache_resets_away_fields(self, history_fetcher):
        """clear_historical_cache() resets the away-entity cache key and count."""
        history_fetcher._historical_load_cache_away_entity = (
            "input_boolean.holiday_mode"
        )
        history_fetcher._away_masked_hours = 4

        history_fetcher.clear_historical_cache()

        assert history_fetcher._historical_load_cache_away_entity is None
        assert history_fetcher.get_away_masked_hours() == 0

    def test_get_away_masked_hours_default_zero(self, history_fetcher):
        """A freshly constructed fetcher reports zero masked hours."""
        assert history_fetcher.get_away_masked_hours() == 0

    def test_acceptance_28_day_trip_restores_home_only_average(self, history_fetcher):
        """28 days of rows, a 7-day trip at 0.4kW vs 1.0kW home: masked equals
        the home-only average for the weekday hour touched; unmasked is lower."""
        home_kw = 1.0
        away_kw = 0.4
        now = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)  # Monday
        # 28 consecutive days ending the day before `now`, one row/day at
        # 08:00 UTC (this test env's default tz is UTC, so as_local is a no-op).
        days = [now.date() - timedelta(days=offset) for offset in range(1, 29)]
        away_days = set(sorted(days)[-7:])  # the most recent 7 of the 28

        rows = [
            {
                "start": datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
                "mean": away_kw if day in away_days else home_kw,
            }
            for day in days
        ]
        intervals = [
            (
                datetime(d.year, d.month, d.day, 8, 0, tzinfo=UTC),
                datetime(d.year, d.month, d.day, 9, 0, tzinfo=UTC),
            )
            for d in sorted(away_days)
        ]

        with _stub_recorder_pipeline(history_fetcher, rows):
            unmasked = history_fetcher._fetch_historical_data_sync(
                "sensor.test", now, away_entity_id=None
            )

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            masked = history_fetcher._fetch_historical_data_sync(
                "sensor.test", now, away_entity_id="input_boolean.holiday_mode"
            )

        assert masked["combined_avg"][8] == pytest.approx(home_kw)
        assert unmasked["combined_avg"][8] < home_kw
        assert masked["away_masked_hours"] == 7


# =============================================================================
# I. AWAY-MODE CONSUMPTION PROFILE (docs/holiday-away/plan.md item 2)
# =============================================================================


class TestAwayProfile:
    """Tests for the away-mode consumption profile and overnight floor."""

    def test_full_hour_away_rows_produce_away_profile(self, history_fetcher):
        """H1: rows inside a fully-away hour populate away_avg/away_counts."""
        days = [datetime(2026, 7, d, 8, 0, tzinfo=UTC) for d in (6, 7, 8)]
        rows = [{"start": day, "mean": 0.5} for day in days]
        intervals = [(day, day + timedelta(hours=1)) for day in days]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result["away_avg"][8] == pytest.approx(0.5)
        assert result["away_counts"][8] == 3

    def test_partial_hour_masked_from_home_but_excluded_from_away(
        self, history_fetcher
    ):
        """H2: a row in an hour only partly covered by the away interval is
        masked out of the at-home profile but never enters away_avg either."""
        row_start = datetime(2026, 7, 8, 8, 0, tzinfo=UTC)
        rows = [{"start": row_start, "mean": 0.7}]
        # Away only from 08:40 onward: the 08:00 hour is only partly away.
        intervals = [
            (
                datetime(2026, 7, 8, 8, 40, tzinfo=UTC),
                datetime(2026, 7, 8, 10, 0, tzinfo=UTC),
            )
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        # Masked out of at-home (the coarse mask is generous: any overlap masks).
        assert result["combined_avg"] == {}
        assert result["away_masked_hours"] == 1
        # But the row never qualifies for the away profile either.
        assert result["away_avg"] == {}
        assert result["away_counts"] == {}

    def test_floor_is_mean_of_at_home_hours_0_1_2(self, history_fetcher):
        """H3: away_floor_kw is the mean of the at-home combined_avg at hours
        0-2; an away row at 01:00 (masked out of at-home) doesn't move it."""
        home_rows = [
            {"start": datetime(2026, 7, d, h, 0, tzinfo=UTC), "mean": 0.3 + h * 0.05}
            for d in (6, 7)
            for h in (0, 1, 2)
        ]
        away_day = datetime(2026, 7, 8, 1, 0, tzinfo=UTC)
        # A wildly different value: if it leaked into the floor, the assert below fails.
        rows = home_rows + [{"start": away_day, "mean": 9.9}]
        intervals = [(away_day, away_day + timedelta(hours=1))]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        expected = sum(result["combined_avg"][h] for h in (0, 1, 2)) / 3
        assert result["away_floor_kw"] == pytest.approx(expected)
        assert result["away_floor_kw"] < 9.9

    def test_floor_partial_hours_present_is_their_mean(self, history_fetcher):
        """H4a: only hours 0 and 1 present at home -> floor is their mean."""
        rows = [
            {"start": datetime(2026, 7, 6, 0, 0, tzinfo=UTC), "mean": 0.2},
            {"start": datetime(2026, 7, 6, 1, 0, tzinfo=UTC), "mean": 0.4},
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=[],
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result["away_floor_kw"] == pytest.approx(0.3)

    def test_masking_accepts_float_timestamp_rows(self, history_fetcher):
        """#1087: HA's statistics_during_period returns 'start' as a float epoch,
        not a datetime; masking must key those rows by the same UTC hour."""
        trip_start = datetime(2026, 7, 6, 10, 30, tzinfo=UTC)
        trip_end = datetime(2026, 7, 8, 15, 10, tzinfo=UTC)
        rows = [
            {
                "start": (
                    datetime(2026, 7, 6, tzinfo=UTC) + timedelta(hours=h)
                ).timestamp(),
                "mean": 0.5,
            }
            for h in range(24 * 4)
        ]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=[(trip_start, trip_end)],
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        # Every hour the trip touches, 10:00 Mon through 15:00 Wed: 54 rows.
        assert result["away_masked_hours"] == 54

    def test_failed_away_fetch_fails_the_whole_fetch(self, history_fetcher):
        """#1086: a failed away fetch (None) returns the empty result, so the
        caller keeps its previous cache and retries instead of caching an
        unmasked profile for the day."""
        rows = [{"start": datetime(2026, 7, 6, 0, 0, tzinfo=UTC), "mean": 0.2}]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=None,
            ),
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result == history_fetcher._empty_result()

    def test_floor_none_when_no_overnight_hours_present(self, history_fetcher):
        """H4b: no data at hours 0-2 at all -> floor is None."""
        rows = [{"start": datetime(2026, 7, 6, 10, 0, tzinfo=UTC), "mean": 1.0}]

        with _stub_recorder_pipeline(history_fetcher, rows):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test",
                datetime(2026, 7, 29, 12, 0, tzinfo=UTC),
                away_entity_id="input_boolean.holiday_mode",
            )

        assert result["away_floor_kw"] is None

    def test_no_entity_means_empty_away_fields_and_no_fetch(self, history_fetcher):
        """H5: away_entity_id=None means no interval fetch and empty away fields."""
        rows = [{"start": datetime(2026, 7, 6, 8, 0, tzinfo=UTC), "mean": 1.0}]

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync"
            ) as mock_fetch,
        ):
            result = history_fetcher._fetch_historical_data_sync(
                "sensor.test", datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
            )

        mock_fetch.assert_not_called()
        assert result["away_avg"] == {}
        assert result["away_counts"] == {}
        assert result["away_floor_kw"] is None

    def test_empty_result_carries_away_keys(self, history_fetcher):
        """H6a: _empty_result() carries the three away keys."""
        result = history_fetcher._empty_result()

        assert result["away_avg"] == {}
        assert result["away_counts"] == {}
        assert result["away_floor_kw"] is None

    def test_get_away_profiles_default(self, history_fetcher):
        """H6b: a fresh fetcher's getter returns empty/None."""
        from custom_components.localshift.forecast.load import AwayProfiles

        assert history_fetcher.get_away_profiles() == AwayProfiles(
            away_avg={}, away_counts={}, floor_kw=None
        )

    def test_clear_historical_cache_resets_away_profile(self, history_fetcher):
        """H6c: clear_historical_cache() resets the away profile fields."""
        history_fetcher._away_avg = {8: 0.5}
        history_fetcher._away_counts = {8: 3}
        history_fetcher._away_floor_kw = 0.35

        history_fetcher.clear_historical_cache()

        profiles = history_fetcher.get_away_profiles()
        assert profiles.away_avg == {}
        assert profiles.away_counts == {}
        assert profiles.floor_kw is None

    @pytest.mark.asyncio
    async def test_long_trip_stores_away_profile_despite_thin_at_home(
        self, history_fetcher
    ):
        """H7a: fewer than 6 at-home hours still stores a rich away profile."""
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.holiday_mode"}
        history_fetcher._away_floor_kw = 0.4  # a floor stored by an earlier fetch

        # Only 3 at-home hours of data.
        home_rows = [
            {"start": datetime(2026, 7, 1, h, 0, tzinfo=UTC), "mean": 1.0}
            for h in (5, 6, 7)
        ]
        # A 10-day trip, every hour fully away every day.
        away_days = [datetime(2026, 7, d, tzinfo=UTC) for d in range(2, 12)]
        away_rows = [
            {"start": day.replace(hour=h), "mean": 0.35}
            for day in away_days
            for h in range(24)
        ]
        rows = home_rows + away_rows
        intervals = [(day, day + timedelta(days=1)) for day in away_days]

        async def _run_sync_job(fn, *args):
            return fn(*args)

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
            patch(
                "homeassistant.components.recorder.get_instance"
            ) as mock_get_instance,
        ):
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(side_effect=_run_sync_job)
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        profiles = history_fetcher.get_away_profiles()
        assert len(profiles.away_avg) == 24
        for hour in range(24):
            assert profiles.away_counts[hour] == 10
        # #1088: the masked count is kept current in this branch too.
        assert history_fetcher.get_away_masked_hours() == 240
        # No at-home rows at hours 0-2 here, so the stored floor (seeded 0.4
        # before the fetch) survives instead of being overwritten with None.
        assert profiles.floor_kw == pytest.approx(0.4)

    @pytest.mark.asyncio
    async def test_failed_fetch_does_not_wipe_stored_away_profile(
        self, history_fetcher
    ):
        """H7b: a failed fetch (recorder error -> _empty_result()) never
        overwrites a previously stored away profile."""
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.holiday_mode"}
        history_fetcher._away_avg = {8: 0.5}
        history_fetcher._away_counts = {8: 5}
        history_fetcher._away_floor_kw = 0.35
        # A stale cache date so the fetch below actually runs.
        history_fetcher._historical_load_cache_date = "2000-01-01"

        with patch(
            "homeassistant.components.recorder.get_instance"
        ) as mock_get_instance:
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(
                return_value=history_fetcher._empty_result()
            )
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        profiles = history_fetcher.get_away_profiles()
        assert profiles.away_avg == {8: 0.5}
        assert profiles.away_counts == {8: 5}
        assert profiles.floor_kw == pytest.approx(0.35)

    @pytest.mark.asyncio
    async def test_success_branch_stores_away_profile_and_floor_via_async_fetch(
        self, history_fetcher
    ):
        """H7c: the normal path — >=6 at-home hours (a normal day, so the
        fetch takes the *success* branch of
        ``async_get_historical_hourly_averages``, not the thin/failed
        else-branch H7a/H7b exercise) plus full-hour away rows, driven end
        to end through the real async fetch with a stubbed recorder rather
        than by seeding ``_away_avg``/``_away_counts``/``_away_floor_kw``
        directly. Proves the three success-branch storage lines actually
        wire the sync fetch's away_avg/away_counts/away_floor_kw through to
        get_away_profiles() — deleting those lines regresses this test even
        though it regresses nothing that only checks the sync result dict.
        """
        history_fetcher.entry.options = {CONF_AWAY_ENTITY: "input_boolean.holiday_mode"}

        # 9 at-home hours (>=6), hours 0-2 at 0.4kW for the floor.
        home_day = datetime(2026, 7, 6, tzinfo=UTC)  # Monday
        home_rows = [
            {"start": home_day.replace(hour=h), "mean": 0.4 if h < 3 else 1.5}
            for h in range(9)
        ]
        # A separate, fully-away hour on another day: feeds away_avg/away_counts.
        away_hour_start = datetime(2026, 7, 8, 20, 0, tzinfo=UTC)
        away_rows = [{"start": away_hour_start, "mean": 0.6}]
        intervals = [(away_hour_start, away_hour_start + timedelta(hours=1))]
        rows = home_rows + away_rows

        async def _run_sync_job(fn, *args):
            return fn(*args)

        with (
            _stub_recorder_pipeline(history_fetcher, rows),
            patch(
                "custom_components.localshift.forecast.history.fetch_away_intervals_sync",
                return_value=intervals,
            ),
            patch(
                "homeassistant.components.recorder.get_instance"
            ) as mock_get_instance,
        ):
            mock_recorder = MagicMock()
            mock_recorder.async_add_executor_job = AsyncMock(side_effect=_run_sync_job)
            mock_get_instance.return_value = mock_recorder

            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        profiles = history_fetcher.get_away_profiles()
        assert profiles.floor_kw == pytest.approx(0.4)
        assert profiles.away_avg[20] == pytest.approx(0.6)
        assert profiles.away_counts[20] == 1


class TestRecencyWeighting:
    """Issue #1331: recency-weighted hourly profiles."""

    @staticmethod
    def _rows(values_by_age_days):
        """One row per age (days before the newest row, 2026-12-18 12:00 UTC)."""
        newest = datetime(2026, 12, 18, 12, tzinfo=UTC)
        return [
            {"start": newest - timedelta(days=age), "mean": kw}
            for age, kw in values_by_age_days.items()
        ]

    @pytest.fixture
    def local_tz(self):
        """Run with a non-UTC HA default timezone, restoring it afterwards."""
        from homeassistant.util import dt as ha_dt

        previous = ha_dt.DEFAULT_TIME_ZONE
        ha_dt.set_default_time_zone(ZoneInfo("Australia/Sydney"))
        yield ZoneInfo("Australia/Sydney")
        ha_dt.set_default_time_zone(previous)

    def test_half_life_halves_the_weight(self, history_fetcher):
        """A sample one half-life (4 days) old counts half as much as the newest."""
        result = history_fetcher._compute_historical_profiles(
            self._rows({0: 3.0, 4: 1.0}), UTC
        )
        # (1.0 * 3.0 + 0.5 * 1.0) / 1.5
        assert next(iter(result["combined_avg"].values())) == pytest.approx(3.5 / 1.5)

    def test_hot_spell_pulls_profile_up(self, history_fetcher):
        """Three hot days outweigh 25 mild ones, well above the flat 28-day mean."""
        mild = {age: 1.0 for age in range(3, 28)}
        hot = {0: 3.0, 1: 3.0, 2: 3.0}
        result = history_fetcher._compute_historical_profiles(
            self._rows({**mild, **hot}), UTC
        )
        weights = {age: 0.5 ** (age / 4) for age in range(28)}
        expected = sum(weights[a] * v for a, v in {**mild, **hot}.items()) / sum(
            weights.values()
        )
        flat_mean = (25 * 1.0 + 3 * 3.0) / 28
        value = next(iter(result["combined_avg"].values()))
        assert value == pytest.approx(expected)
        assert value > flat_mean * 1.4

    def test_bucket_averages_are_weighted_and_counts_stay_full_window(
        self, history_fetcher, local_tz
    ):
        """Day, weekday and weekend averages share the weights; counts do not."""
        # Fridays at 12:00 UTC: 18, 11, 4 Dec and 27 Nov. Local Sydney 23:00.
        result = history_fetcher._compute_historical_profiles(
            self._rows({0: 3.0, 7: 1.0, 14: 1.0, 21: 1.0}), local_tz
        )
        friday = 4
        weights = [0.5 ** (age / 4) for age in (0, 7, 14, 21)]
        expected = (3.0 * weights[0] + sum(weights[1:])) / sum(weights)
        assert result["daily_avg"][friday][23] == pytest.approx(expected)
        assert result["weekday_avg"][23] == pytest.approx(expected)
        assert result["combined_avg"][23] == pytest.approx(expected)
        assert result["daily_counts"][friday][23] == 4
        assert result["weekday_counts"][23] == 4

    def test_local_timezone_assigns_hour_and_weekday(self, history_fetcher, local_tz):
        """22:00 UTC on a Friday is 09:00 Saturday in Sydney (UTC+11 in December)."""
        rows = [{"start": datetime(2026, 12, 18, 22, tzinfo=UTC), "mean": 2.0}]
        result = history_fetcher._compute_historical_profiles(rows, local_tz)
        assert result["combined_avg"] == {9: pytest.approx(2.0)}
        assert result["daily_avg"][5] == {9: pytest.approx(2.0)}
        assert result["weekend_avg"] == {9: pytest.approx(2.0)}

    def test_profile_source_follows_full_window_counts(self, history_fetcher):
        """profile_source is decided from the same counts the buckets report."""
        newest = datetime(2026, 12, 18, 12, tzinfo=UTC)
        rows = [
            {"start": newest - timedelta(days=d, hours=h), "mean": 1.0}
            for d in range(28)
            for h in range(24)
        ]
        result = history_fetcher._compute_historical_profiles(rows, UTC)
        assert result["profile_source"] == "weekday_weekend"
        assert max(result["weekday_counts"].values()) >= MIN_SAMPLES_PER_HOUR

    def test_very_old_sample_does_not_divide_by_zero(self, history_fetcher):
        """A weight that underflows to 0.0 must not raise."""
        rows = self._rows({0: 1.0, 20000: 5.0})
        result = history_fetcher._compute_historical_profiles(rows, UTC)
        assert next(iter(result["combined_avg"].values())) == pytest.approx(1.0)

    def test_weighted_bucket_still_wins_in_resolver(self, history_fetcher):
        """Re-enabled, a bucket with its own weekday/weekend shape still wins."""
        from custom_components.localshift.forecast.load import (
            LoadForecaster,
            LoadProfiles,
        )

        newest = datetime(2026, 12, 18, 12, tzinfo=UTC)  # a Friday
        rows = []
        for age in range(28):
            start = newest - timedelta(days=age)
            weekend = start.weekday() >= 5
            rows.append({"start": start, "mean": 4.0 if weekend else 1.0})
        result = history_fetcher._compute_historical_profiles(rows, UTC)
        forecaster = LoadForecaster(history_fetcher.entry)
        forecaster.set_daily_profiles(
            LoadProfiles(
                daily_avg=result["daily_avg"],
                daily_counts=result["daily_counts"],
                weekday_avg=result["weekday_avg"],
                weekday_counts=result["weekday_counts"],
                weekend_avg=result["weekend_avg"],
                weekend_counts=result["weekend_counts"],
            )
        )
        saturday, wednesday = 5, 2
        hour = next(iter(result["combined_avg"]))
        sat, sat_tags = forecaster._resolve_daily_profile(
            saturday, result["combined_avg"]
        )
        wed, wed_tags = forecaster._resolve_daily_profile(
            wednesday, result["combined_avg"]
        )
        assert sat[hour] == pytest.approx(4.0)
        assert wed[hour] == pytest.approx(1.0)
        assert sat_tags[hour] == "day_5" and wed_tags[hour] == "day_2"

    def test_unparseable_rows_leave_profiles_empty(self, history_fetcher):
        """No usable row: nothing to weight, no crash."""
        result = history_fetcher._compute_historical_profiles(
            [
                {"start": "garbage", "mean": 1.0},
                {"start": None, "mean": None},
                {"start": datetime(2026, 12, 18, tzinfo=UTC), "mean": "unavailable"},
            ],
            UTC,
        )
        assert result["combined_avg"] == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enabled", [False, True])
    async def test_served_buckets_follow_the_switch(
        self, history_fetcher, monkeypatch, enabled
    ):
        """Disabled (#1331): no buckets are served and the source says combined."""
        monkeypatch.setattr(
            "custom_components.localshift.forecast.history.LOAD_DAY_BUCKETS_ENABLED",
            enabled,
        )
        newest = datetime(2026, 12, 18, 12, tzinfo=UTC)
        rows = [
            {"start": newest - timedelta(days=d, hours=h), "mean": 1.0}
            for d in range(28)
            for h in range(24)
        ]
        computed = history_fetcher._compute_historical_profiles(rows, UTC)
        assert computed["profile_source"] == "weekday_weekend"  # always truthful
        history_fetcher._historical_load_cache_date = "2020-01-01"
        with patch("homeassistant.components.recorder.get_instance") as get_instance:
            recorder = MagicMock()
            recorder.async_add_executor_job = AsyncMock(return_value=computed)
            get_instance.return_value = recorder
            await history_fetcher.async_get_historical_hourly_averages("sensor.test")

        assert history_fetcher.get_profile_source() == (
            "weekday_weekend" if enabled else "combined_fallback"
        )
        weekday_avg, weekday_counts = history_fetcher.get_weekday_profile()
        daily_avg, daily_counts = history_fetcher.get_daily_profiles()
        assert bool(weekday_avg) is enabled and bool(weekday_counts) is enabled
        assert bool(daily_avg) is enabled and bool(daily_counts) is enabled
        assert history_fetcher.get_cached_hourly_averages()


def _result(kw, hours=24):
    return {
        "combined_avg": dict.fromkeys(range(hours), kw),
        "combined_counts": dict.fromkeys(range(hours), 1),
        "profile_source": "combined_fallback",
    }


@contextmanager
def _recorder(results, running=None):
    """Each read takes the next result; ``running`` records overlap."""
    from homeassistant.components import recorder

    reads = iter(results)

    async def job(*args):
        if running is not None:
            running.append(running[-1] + 1)
        await asyncio.sleep(0)
        if running is not None:
            running.append(running[-1] - 1)
        return next(reads)

    instance = MagicMock(async_add_executor_job=job)
    with patch.object(recorder, "get_instance", return_value=instance):
        yield


async def test_a_refresh_reads_again_although_today_is_cached(history_fetcher):
    with _recorder([_result(1.0), _result(2.0)]):
        await history_fetcher.async_get_historical_hourly_averages("sensor.load")
        assert await history_fetcher.async_refresh_historical_load("sensor.load")

    assert history_fetcher.get_cached_hourly_averages()[0] == 2.0


@pytest.mark.parametrize("bad", [{}, _result(9.0, hours=5)], ids=["failed", "short"])
async def test_a_bad_refresh_keeps_the_old_profile_and_its_label(history_fetcher, bad):
    with _recorder([_result(1.0), dict(bad)]):
        await history_fetcher.async_get_historical_hourly_averages("sensor.load")
        assert not await history_fetcher.async_refresh_historical_load("sensor.load")

    assert history_fetcher.get_cached_hourly_averages()[0] == 1.0
    assert history_fetcher._historical_load_source == "statistics"


async def test_a_bad_first_read_is_labelled_as_the_fallback(history_fetcher):
    with _recorder([{}]):
        assert not await history_fetcher.async_refresh_historical_load("sensor.load")

    assert history_fetcher._historical_load_source == "live_load_fallback"


@pytest.mark.parametrize(
    "read", ["async_get_historical_hourly_averages", "async_refresh_historical_load"]
)
async def test_a_lost_read_is_given_up_and_the_next_one_reads(history_fetcher, read):
    from homeassistant.components import recorder

    from custom_components.localshift.forecast import history

    lost = []

    async def job(*args):
        if not lost:
            lost.append(True)
            await asyncio.Event().wait()
        return _result(2.0)

    instance = MagicMock(async_add_executor_job=job)
    with (
        patch.object(recorder, "get_instance", return_value=instance),
        patch.object(history, "HISTORY_READ_TIMEOUT", 0.01),
    ):
        await asyncio.wait_for(getattr(history_fetcher, read)("sensor.load"), 2)
        assert history_fetcher._historical_load_source == "live_load_fallback"
        await history_fetcher.async_get_historical_hourly_averages("sensor.load")

    assert history_fetcher.get_cached_hourly_averages()[0] == 2.0


async def test_a_lost_reread_keeps_the_old_profile_and_its_label(history_fetcher):
    from custom_components.localshift.forecast import history

    with _recorder([_result(1.0)]):
        await history_fetcher.async_get_historical_hourly_averages("sensor.load")

    async def job(*args):
        await asyncio.Event().wait()

    from homeassistant.components import recorder

    instance = MagicMock(async_add_executor_job=job)
    history_fetcher._historical_load_cache_date = "2000-01-01"
    with (
        patch.object(recorder, "get_instance", return_value=instance),
        patch.object(history, "HISTORY_READ_TIMEOUT", 0.01),
    ):
        await asyncio.wait_for(
            history_fetcher.async_get_historical_hourly_averages("sensor.load"), 2
        )

    assert history_fetcher.get_cached_hourly_averages()[0] == 1.0
    assert history_fetcher._historical_load_source == "statistics"


async def test_two_refreshes_and_a_tick_never_read_at_once(history_fetcher):
    running = [0]
    with _recorder([_result(1.0), _result(2.0), _result(3.0)], running):
        await asyncio.gather(
            history_fetcher.async_refresh_historical_load("sensor.load"),
            history_fetcher.async_refresh_historical_load("sensor.load"),
            history_fetcher.async_get_historical_hourly_averages("sensor.load"),
        )

    assert max(running) == 1
    assert history_fetcher.get_cached_hourly_averages()[0] == 2.0
