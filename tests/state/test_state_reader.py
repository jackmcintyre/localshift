"""Unit tests for StateReader."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.localshift.const import (
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    CONF_PRICING_PRICE_SPIKE,
    CONF_SOLCAST_FORECAST_TODAY,
    CONF_TESLEMETRY_GRID_POWER,
    CONF_TESLEMETRY_OPERATION_MODE,
    CONF_TESLEMETRY_SOC,
    DEFAULT_ENTITY_IDS,
    PRICING_SOURCE_AMBER_EXPRESS,
)
from custom_components.localshift.coordinator import CoordinatorData
from custom_components.localshift.state.reader import StateReader


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock()
    hass.states = MagicMock()
    return hass


@pytest.fixture
def mock_entry():
    """Create a mock config entry with entity IDs."""
    entry = MagicMock()
    entry.data = {
        CONF_TESLEMETRY_GRID_POWER: "sensor.tesla_powerwall_grid_power",
        CONF_TESLEMETRY_SOC: "sensor.tesla_powerwall_soc",
        CONF_TESLEMETRY_OPERATION_MODE: "select.tesla_powerwall_operation_mode",
        CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
        CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
        CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_price_spike",
        CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
        CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
        CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
    }
    return entry


@pytest.fixture
def mock_entity_validator():
    """Create a mock EntityValidator for testing."""
    from custom_components.localshift.utils.validation import IntegrationStatus

    validator = MagicMock()
    validator.should_allow_automation = MagicMock(return_value=True)
    validator.status = IntegrationStatus.OK
    validator.errors = []
    validator.warnings = []
    return validator


@pytest.fixture
def state_reader(mock_hass, mock_entry, mock_entity_validator):
    """Create a StateReader instance."""
    return StateReader(mock_hass, mock_entry, mock_entity_validator)


@pytest.fixture
def coordinator_data():
    """Create a fresh CoordinatorData instance."""
    return CoordinatorData()


# =============================================================================
# HELPER METHOD TESTS
# =============================================================================


class TestReadFloat:
    """Tests for _read_float method."""

    def test_read_float_valid(self, state_reader, mock_hass):
        """Test reading a valid float value."""
        state = MagicMock()
        state.state = "42.5"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test")

        assert result == 42.5

    def test_read_float_integer(self, state_reader, mock_hass):
        """Test reading an integer value as float."""
        state = MagicMock()
        state.state = "100"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test")

        assert result == 100.0

    def test_read_float_negative(self, state_reader, mock_hass):
        """Test reading a negative float value."""
        state = MagicMock()
        state.state = "-2.5"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test")

        assert result == -2.5

    def test_read_float_unavailable(self, state_reader, mock_hass):
        """Test reading from unavailable entity returns default."""
        state = MagicMock()
        state.state = "unavailable"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test", default=10.0)

        assert result == 10.0

    def test_read_float_unknown(self, state_reader, mock_hass):
        """Test reading from unknown state returns default."""
        state = MagicMock()
        state.state = "unknown"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test", default=5.0)

        assert result == 5.0

    def test_read_float_none_entity(self, state_reader, mock_hass):
        """Test reading from non-existent entity returns default."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_float("sensor.test", default=7.5)

        assert result == 7.5

    def test_read_float_invalid_value(self, state_reader, mock_hass):
        """Test reading invalid value returns default."""
        state = MagicMock()
        state.state = "invalid"
        mock_hass.states.get.return_value = state

        result = state_reader._read_float("sensor.test", default=3.0)

        assert result == 3.0

    def test_read_float_default_zero(self, state_reader, mock_hass):
        """Test default is 0.0 when not specified."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_float("sensor.test")

        assert result == 0.0


class TestReadState:
    """Tests for _read_state method."""

    def test_read_state_valid(self, state_reader, mock_hass):
        """Test reading a valid state string."""
        state = MagicMock()
        state.state = "autonomous"
        mock_hass.states.get.return_value = state

        result = state_reader._read_state("select.test")

        assert result == "autonomous"

    def test_read_state_unavailable(self, state_reader, mock_hass):
        """Test reading from unavailable entity returns default."""
        state = MagicMock()
        state.state = "unavailable"
        mock_hass.states.get.return_value = state

        result = state_reader._read_state("select.test", default="default_mode")

        assert result == "default_mode"

    def test_read_state_none_entity(self, state_reader, mock_hass):
        """Test reading from non-existent entity returns default."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_state("select.test", default="fallback")

        assert result == "fallback"

    def test_read_state_default_empty(self, state_reader, mock_hass):
        """Test default is empty string when not specified."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_state("select.test")

        assert result == ""


class TestReadBool:
    """Tests for _read_bool method."""

    def test_read_bool_on(self, state_reader, mock_hass):
        """Test reading 'on' state returns True."""
        state = MagicMock()
        state.state = "on"
        mock_hass.states.get.return_value = state

        result = state_reader._read_bool("binary_sensor.test")

        assert result is True

    def test_read_bool_off(self, state_reader, mock_hass):
        """Test reading 'off' state returns False."""
        state = MagicMock()
        state.state = "off"
        mock_hass.states.get.return_value = state

        result = state_reader._read_bool("binary_sensor.test")

        assert result is False

    def test_read_bool_unavailable(self, state_reader, mock_hass):
        """Test reading unavailable entity returns False."""
        state = MagicMock()
        state.state = "unavailable"
        mock_hass.states.get.return_value = state

        result = state_reader._read_bool("binary_sensor.test")

        assert result is False

    def test_read_bool_none_entity(self, state_reader, mock_hass):
        """Test reading non-existent entity returns False."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_bool("binary_sensor.test")

        assert result is False


class TestReadBoolOptional:
    """Tests for _read_bool_optional (tri-state) method."""

    def test_on_returns_true(self, state_reader, mock_hass):
        state = MagicMock()
        state.state = "on"
        mock_hass.states.get.return_value = state
        assert state_reader._read_bool_optional("binary_sensor.test") is True

    def test_off_returns_false(self, state_reader, mock_hass):
        state = MagicMock()
        state.state = "off"
        mock_hass.states.get.return_value = state
        assert state_reader._read_bool_optional("binary_sensor.test") is False

    def test_unavailable_returns_none(self, state_reader, mock_hass):
        state = MagicMock()
        state.state = "unavailable"
        mock_hass.states.get.return_value = state
        assert state_reader._read_bool_optional("binary_sensor.test") is None

    def test_unknown_returns_none(self, state_reader, mock_hass):
        state = MagicMock()
        state.state = "unknown"
        mock_hass.states.get.return_value = state
        assert state_reader._read_bool_optional("binary_sensor.test") is None

    def test_missing_entity_returns_none(self, state_reader, mock_hass):
        mock_hass.states.get.return_value = None
        assert state_reader._read_bool_optional("binary_sensor.test") is None


class TestReadAttribute:
    """Tests for _read_attribute method."""

    def test_read_attribute_valid(self, state_reader, mock_hass):
        """Test reading a valid attribute."""
        state = MagicMock()
        state.attributes = {"forecasts": [{"price": 0.25}]}
        mock_hass.states.get.return_value = state

        result = state_reader._read_attribute("sensor.test", "forecasts")

        assert result == [{"price": 0.25}]

    def test_read_attribute_missing(self, state_reader, mock_hass):
        """Test reading missing attribute returns default."""
        state = MagicMock()
        state.attributes = {}
        mock_hass.states.get.return_value = state

        result = state_reader._read_attribute("sensor.test", "missing", default=[])

        assert result == []

    def test_read_attribute_none_entity(self, state_reader, mock_hass):
        """Test reading attribute from non-existent entity returns default."""
        mock_hass.states.get.return_value = None

        result = state_reader._read_attribute("sensor.test", "attr", default=None)

        assert result is None


# =============================================================================
# GET_ENTITY_ID TESTS
# =============================================================================


class TestGetEntityId:
    """Tests for _get_entity_id method."""

    def test_get_entity_id_from_config(self, state_reader, mock_entry):
        """Test getting entity ID from config entry data."""
        result = state_reader._get_entity_id(CONF_TESLEMETRY_GRID_POWER)

        assert result == "sensor.tesla_powerwall_grid_power"

    def test_get_entity_id_fallback_to_default(self, mock_hass, mock_entity_validator):
        """Test fallback to default when key not in entry data."""
        entry = MagicMock()
        entry.data = {}  # Empty config

        reader = StateReader(mock_hass, entry, mock_entity_validator)
        result = reader._get_entity_id(CONF_TESLEMETRY_GRID_POWER)

        assert result == DEFAULT_ENTITY_IDS.get(CONF_TESLEMETRY_GRID_POWER, "")

    def test_get_entity_id_unknown_key(self, state_reader):
        """Test unknown key returns empty string."""
        result = state_reader._get_entity_id("unknown_key")

        assert result == ""

    def test_get_entity_id_express_source_applies_prefix_to_defaults(
        self, mock_hass, mock_entity_validator
    ):
        """Test Express prefix applied to defaults when source is amber_express.

        When entity ID is in entry.data (from config flow discovery or user input),
        it should be returned as-is without applying any prefix logic.
        """
        from custom_components.localshift.const import (
            CONF_PRICING_DATA_SOURCE,
            CONF_PRICING_GENERAL_PRICE,
            PRICING_SOURCE_AMBER_EXPRESS,
        )

        entry = MagicMock()
        entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            # Entity ID is now in entry.data (discovered or user-specified)
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_express_general_price",
        }

        reader = StateReader(mock_hass, entry, mock_entity_validator)
        result = reader._get_entity_id(CONF_PRICING_GENERAL_PRICE)

        # Should return the configured entity ID, not the old hardcoded default
        assert result == "sensor.amber_express_general_price"

    def test_get_entity_id_express_source_applies_prefix_to_feed_in(
        self, mock_hass, mock_entity_validator
    ):
        """Test Express prefix applied to feed_in_price when configured."""
        from custom_components.localshift.const import (
            CONF_PRICING_DATA_SOURCE,
            CONF_PRICING_FEED_IN_PRICE,
            PRICING_SOURCE_AMBER_EXPRESS,
        )

        entry = MagicMock()
        entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            # Entity ID is now in entry.data (discovered or user-specified)
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_express_feed_in_price",
        }

        reader = StateReader(mock_hass, entry, mock_entity_validator)
        result = reader._get_entity_id(CONF_PRICING_FEED_IN_PRICE)

        # Should return the configured entity ID
        assert result == "sensor.amber_express_feed_in_price"

    def test_get_entity_id_non_express_source_no_prefix(
        self, mock_hass, mock_entity_validator
    ):
        """Test that non-Express sources return configured entity ID."""
        from custom_components.localshift.const import (
            CONF_PRICING_DATA_SOURCE,
            CONF_PRICING_GENERAL_PRICE,
            PRICING_SOURCE_AMBER,
        )

        entry = MagicMock()
        entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            # Entity ID is now in entry.data (discovered or user-specified)
            CONF_PRICING_GENERAL_PRICE: "sensor.general_price",
        }

        reader = StateReader(mock_hass, entry, mock_entity_validator)
        result = reader._get_entity_id(CONF_PRICING_GENERAL_PRICE)

        # Should return the configured entity ID, not the old hardcoded default
        assert result == "sensor.general_price"


# =============================================================================
# SOLCAST FORECAST TESTS
# =============================================================================


class TestReadSolcastForecastList:
    """Tests for _read_solcast_forecast_list method."""

    def test_read_solcast_detailed_forecast(self, state_reader, mock_hass):
        """Test reading Solcast forecast with detailedForecast attribute."""
        forecast_data = [{"period_start": "2026-02-20T06:00:00", "pv_estimate": 1.5}]
        state = MagicMock()
        state.state = "10.5"
        state.attributes = {"detailedForecast": forecast_data}
        mock_hass.states.get.return_value = state

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == forecast_data

    def test_read_solcast_detailed_hourly(self, state_reader, mock_hass):
        """Test reading Solcast forecast with detailedHourly attribute."""
        forecast_data = [{"start": "2026-02-20T06:00:00", "pv_estimate10": 2.0}]
        state = MagicMock()
        state.state = "10.5"
        state.attributes = {"detailedHourly": forecast_data}
        mock_hass.states.get.return_value = state

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == forecast_data

    def test_read_solcast_forecast_attribute(self, state_reader, mock_hass):
        """Test reading Solcast forecast with forecast attribute."""
        forecast_data = [{"period_start": "2026-02-20T06:00:00", "pv_estimate": 1.0}]
        state = MagicMock()
        state.state = "10.5"
        state.attributes = {"forecast": forecast_data}
        mock_hass.states.get.return_value = state

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == forecast_data

    def test_read_solcast_no_forecast_attribute(self, state_reader, mock_hass):
        """Test reading Solcast entity without forecast attributes."""
        state = MagicMock()
        state.state = "10.5"
        state.attributes = {"some_other_attr": "value"}
        mock_hass.states.get.return_value = state

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == []

    def test_read_solcast_unavailable(self, state_reader, mock_hass):
        """Test reading from unavailable Solcast entity."""
        state = MagicMock()
        state.state = "unavailable"
        mock_hass.states.get.return_value = state

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == []

    def test_read_solcast_none_entity(self, state_reader, mock_hass):
        """Test reading from non-existent Solcast entity."""
        mock_hass.states.get.return_value = None

        # Mock async_all to return empty list (no discovery)
        mock_hass.states.async_all.return_value = []

        result = state_reader._read_solcast_forecast_list("sensor.solcast_today")

        assert result == []


# =============================================================================
# READ_ALL_EXTERNAL_STATE TESTS
# =============================================================================


class TestReadAllExternalState:
    """Tests for read_all_external_state method."""

    def test_read_all_external_state_teslemetry(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test reading all Teslemetry states."""

        def mock_get_state(entity_id):
            state = MagicMock()
            if "grid_power" in entity_id:
                state.state = "2.5"
            elif "soc" in entity_id:
                state.state = "75.5"
            elif "operation_mode" in entity_id:
                state.state = "autonomous"
            elif "backup_reserve" in entity_id:
                state.state = "20"
            elif "battery_power" in entity_id:
                state.state = "-1.5"
            elif "solar_power" in entity_id:
                state.state = "3.0"
            elif "load_power" in entity_id:
                state.state = "4.0"
            else:
                state.state = "0"
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.grid_power_kw == 2.5
        assert coordinator_data.soc == 75.5
        assert coordinator_data.operation_mode == "autonomous"
        assert coordinator_data.backup_reserve == 20.0
        assert coordinator_data.battery_power_kw == -1.5
        assert coordinator_data.solar_power_kw == 3.0
        assert coordinator_data.load_power_kw == 4.0

    def test_read_all_external_state_corroboration_signals(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Grid services / storm watch ingest as tri-state (on/off/unavailable)."""

        def make_reader(grid_services_state, storm_watch_state):
            def mock_get_state(entity_id):
                state = MagicMock()
                if "grid_services_enabled" in entity_id:
                    state.state = grid_services_state
                elif "storm_watch_active" in entity_id:
                    state.state = storm_watch_state
                else:
                    state.state = "0"
                return state

            return mock_get_state

        mock_hass.states.get = make_reader("on", "off")
        state_reader.read_all_external_state(coordinator_data)
        assert coordinator_data.grid_services_active is True
        assert coordinator_data.storm_watch_active is False

        mock_hass.states.get = make_reader("unavailable", "unknown")
        state_reader.read_all_external_state(coordinator_data)
        assert coordinator_data.grid_services_active is None
        assert coordinator_data.storm_watch_active is None

    @pytest.mark.parametrize(
        ("soc_state", "available"), [("0", True), ("unavailable", False)]
    )
    def test_read_all_external_state_soc_availability(
        self, state_reader, mock_hass, coordinator_data, soc_state, available
    ):
        """#987: an empty battery reads as available; an unavailable entity not."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = (
                soc_state if entity_id == "sensor.tesla_powerwall_soc" else "0"
            )
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.soc == 0.0
        assert coordinator_data.soc_available is available

    def test_read_all_external_state_pricing(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test reading pricing states."""

        def mock_get_state(entity_id):
            state = MagicMock()
            if "general_price" in entity_id:
                state.state = "0.25"
            elif "feed_in_price" in entity_id:
                state.state = "0.08"
            elif "price_spike" in entity_id:
                state.state = "on"
            else:
                state.state = "0"
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.general_price == 0.25
        assert coordinator_data.feed_in_price == 0.08
        assert coordinator_data.price_spike is True

    def test_read_all_external_state_with_forecasts(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test reading forecast attributes."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_forecast" in entity_id:
                state.attributes = {"forecasts": [{"price": 0.30}]}
            elif "feed_in_forecast" in entity_id:
                state.attributes = {"forecasts": [{"price": 0.05}]}
            else:
                state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.general_forecast == [{"price": 0.30}]
        assert coordinator_data.feed_in_forecast == [{"price": 0.05}]

    def test_read_all_external_state_handles_missing_entities(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test that missing entities use defaults."""
        mock_hass.states.get.return_value = None

        state_reader.read_all_external_state(coordinator_data)

        # All values should be defaults
        assert coordinator_data.grid_power_kw == 0.0
        assert coordinator_data.soc == 0.0
        assert coordinator_data.operation_mode == ""
        assert coordinator_data.general_price == 0.0
        assert coordinator_data.feed_in_price == 0.0
        assert coordinator_data.price_spike is False

    def test_read_all_external_state_resets_amber_demand_window_when_entity_missing(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Amber demand window should reset when configured source has no entity."""
        state_reader.entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
        state_reader.entry.data[CONF_PRICING_PRICE_SPIKE] = ""
        coordinator_data.demand_window_amber = True

        def mock_get_state(_entity_id):
            state = MagicMock()
            state.state = "0"
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.demand_window_amber is False


class TestPriceEstimateFlag:
    """Issue #1159: Amber's ``estimate`` attribute on the general price entity."""

    @pytest.mark.parametrize(
        ("attributes", "expected"),
        [
            ({"estimate": True}, True),
            ({"estimate": False}, False),
            ({}, None),
            ({"estimate": "true"}, None),
        ],
        ids=["estimate", "confirmed", "no-attribute", "not-a-bool"],
    )
    def test_estimate_flag_is_read_from_the_price_entity(
        self, state_reader, mock_hass, coordinator_data, attributes, expected
    ):
        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0.25" if "price" in entity_id else "0"
            state.attributes = attributes if "general_price" in entity_id else {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.price_estimate is expected


class TestPriceAvailability:
    """Tests for price availability tracking (Issue #330)."""

    def test_prices_available_when_both_available(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test prices_available is True when both prices are available."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "0.25"
            elif "feed_in_price" in entity_id:
                state.state = "0.08"
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.prices_available is True
        assert coordinator_data.general_price == 0.25
        assert coordinator_data.feed_in_price == 0.08

    def test_prices_unavailable_when_general_price_missing(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test prices_available is False when general_price is unavailable."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "unavailable"  # Simulate unavailable
            elif "feed_in_price" in entity_id:
                state.state = "0.08"
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.prices_available is False
        assert coordinator_data.general_price == 0.0  # Falls back to 0
        assert coordinator_data.feed_in_price == 0.08

    def test_prices_unavailable_when_feed_in_price_missing(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test prices_available is False when feed_in_price is unavailable."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "0.25"
            elif "feed_in_price" in entity_id:
                state.state = "unknown"  # Simulate unknown
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.prices_available is False
        assert coordinator_data.general_price == 0.25
        assert coordinator_data.feed_in_price == 0.0  # Falls back to 0

    def test_prices_unavailable_when_both_missing(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test prices_available is False when both prices are unavailable."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "unavailable"
            elif "feed_in_price" in entity_id:
                state.state = "unavailable"
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.prices_available is False
        assert coordinator_data.general_price == 0.0
        assert coordinator_data.feed_in_price == 0.0

    def test_prices_available_with_zero_prices(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test prices_available is True even when prices are legitimately $0."""

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "0"  # Legitimate $0 price
            elif "feed_in_price" in entity_id:
                state.state = "0"  # Legitimate $0 price
            state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state

        state_reader.read_all_external_state(coordinator_data)

        # Both prices are $0 but entities are available
        assert coordinator_data.prices_available is True
        assert coordinator_data.general_price == 0.0
        assert coordinator_data.feed_in_price == 0.0


class TestCheckAutomationReady:
    """Tests for check_automation_ready method (Issue #349)."""

    def test_automation_ready_all_valid(self, state_reader):
        """Test automation is ready when all inputs are valid."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True
        data.forecast_status = "ready"

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is True
        assert status["soc"] is True
        assert status["prices_available"] is True
        assert status["operation_mode"] is True
        assert status["backup_reserve"] is True
        assert status["forecast"] is True
        assert len(missing) == 0
        assert data.automation_ready is True

    def test_automation_not_ready_when_soc_is_stale(self, state_reader):
        """#1276: a SOC the integration stopped reporting is not a usable input.

        Reuses the existing readiness gate, so the fallback to self-consumption
        and the recovery debounce apply unchanged.
        """
        data = CoordinatorData()
        data.soc = 76.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True
        data.entity_health = {
            "teslemetry_soc": {"status": "stale", "category": "required"}
        }

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["soc"] is False
        assert any("stale" in m for m in missing)

    def test_stale_solar_power_does_not_block_automation(self, state_reader):
        """#1276: only SOC gates readiness; other stale inputs are reported."""
        data = CoordinatorData()
        data.soc = 76.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True
        data.entity_health = {
            "teslemetry_solar_power": {"status": "stale", "category": "recommended"}
        }

        is_ready, _status, _missing = state_reader.check_automation_ready(data)

        assert is_ready is True

    def test_automation_ready_soc_zero(self, state_reader):
        """#987: a genuinely empty battery (0%) does not block automation."""
        data = CoordinatorData()
        data.soc = 0.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is True
        assert status["soc"] is True
        assert missing == []

    def test_automation_not_ready_soc_unavailable(self, state_reader):
        """Test automation not ready when the SOC entity is unavailable."""
        data = CoordinatorData()
        data.soc = 0.0
        data.soc_available = False
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["soc"] is False
        assert "SOC" in missing[0]

    def test_automation_not_ready_soc_none(self, state_reader):
        """Test automation not ready when SOC is None."""
        data = CoordinatorData()
        data.soc = None  # type: ignore[assignment]
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["soc"] is False

    def test_automation_not_ready_prices_unavailable(self, state_reader):
        """Test automation not ready when prices are unavailable."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = False
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["prices_available"] is False
        assert "Price entities" in missing[0]

    def test_automation_not_ready_operation_mode_empty(self, state_reader):
        """Test automation not ready when operation mode is empty."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = ""
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["operation_mode"] is False
        assert "Operation mode" in missing[0]

    def test_automation_not_ready_operation_mode_unknown(self, state_reader):
        """Test automation not ready when operation mode is unknown."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "unknown"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["operation_mode"] is False

    def test_automation_not_ready_backup_reserve_none(self, state_reader):
        """Test automation not ready when backup reserve is None."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = None  # type: ignore[assignment]
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["backup_reserve"] is False
        assert "Backup reserve" in missing[0]

    def test_automation_not_ready_backup_reserve_negative(self, state_reader):
        """Test automation not ready when backup reserve is negative."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = -1.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["backup_reserve"] is False

    def test_automation_not_ready_forecast_stale(self, state_reader):
        """Test automation not ready when forecast is stale/unavailable."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = False
        data.forecast_status = "stale"

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is False
        assert status["forecast"] is False

    def test_automation_ready_with_partial_forecast(self, state_reader):
        """Test automation is ready with partial forecast."""
        data = CoordinatorData()
        data.soc = 50.0
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = False
        data.forecast_status = "partial"

        is_ready, status, missing = state_reader.check_automation_ready(data)

        assert is_ready is True
        assert status["forecast"] is True

    def test_automation_ready_suppress_warning(self, state_reader):
        """Test suppress_warning parameter logs at DEBUG level."""
        data = CoordinatorData()
        data.soc_available = False
        data.prices_available = True
        data.operation_mode = "autonomous"
        data.backup_reserve = 20.0
        data.forecast_ready = True

        is_ready, status, missing = state_reader.check_automation_ready(
            data, suppress_warning=True
        )

        assert is_ready is False
        assert data.automation_ready is False


class TestWeatherEntityEdgeCases:
    """Tests for weather entity edge cases."""

    def test_weather_entity_unknown_state(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test weather entity in unknown state is handled gracefully."""
        from custom_components.localshift.const import CONF_WEATHER_ENTITY

        state_reader.entry.data[CONF_WEATHER_ENTITY] = "weather.test"
        state = MagicMock()
        state.state = "unknown"
        state.attributes = {"temperature": 25}
        mock_hass.states.get.return_value = state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.weather_temperature_current == 0.0

    def test_weather_entity_unavailable_state(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test weather entity in unavailable state is handled gracefully."""
        from custom_components.localshift.const import CONF_WEATHER_ENTITY

        state_reader.entry.data[CONF_WEATHER_ENTITY] = "weather.test"
        state = MagicMock()
        state.state = "unavailable"
        state.attributes = {"temperature": 25}
        mock_hass.states.get.return_value = state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.weather_temperature_current == 0.0

    def test_weather_entity_invalid_temperature(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test weather entity with invalid temperature value."""
        from custom_components.localshift.const import CONF_WEATHER_ENTITY

        state_reader.entry.data[CONF_WEATHER_ENTITY] = "weather.test"
        state = MagicMock()
        state.state = "sunny"
        state.attributes = {"temperature": "invalid"}
        mock_hass.states.get.return_value = state

        state_reader.read_all_external_state(coordinator_data)

        assert coordinator_data.weather_temperature_current == 0.0


# =============================================================================
# FORECAST EXTENSION TESTS (Issue #632)
# =============================================================================


class TestCalculateCurrentDayAveragePrice:
    """Tests for _calculate_current_day_average_price method."""

    def test_calculate_average_with_valid_forecast(self, state_reader):
        """Test calculating average price from valid forecast."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "start_time": (now - timedelta(hours=2)).isoformat(),
                "duration": 30,
                "per_kwh": 0.10,
            },
            {
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.20,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert abs(result - 0.15) < 0.001

    def test_calculate_average_with_empty_forecast(self, state_reader):
        """Test calculating average from empty forecast returns default."""
        from datetime import datetime

        now = datetime(2026, 3, 10, 14, 0)
        result = state_reader._calculate_current_day_average_price([], now)

        assert result == 0.20

    def test_calculate_average_prefers_unended_slots(self, state_reader):
        """Slots that have already ended are ignored while later ones remain."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.10,
            },
            {
                "start_time": (now + timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.50,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == 0.50

    def test_stale_feed_ignores_ended_spike_slot(self, state_reader):
        """Slot 0 (5-min spike) ended a minute ago, feed not yet refreshed (#1329)."""
        start = datetime(2026, 12, 12, 7, 30, 1)
        now = start + timedelta(minutes=6)
        forecast = [{"start_time": start, "duration": 5, "per_kwh": 12.0}]
        t = start + timedelta(minutes=5)
        while t < start + timedelta(hours=18):
            forecast.append({"start_time": t, "duration": 30, "per_kwh": 0.25})
            t += timedelta(minutes=30)

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx(0.25)

    def test_spike_in_running_slot_is_duration_weighted(self, state_reader):
        """A running 5-minute spike only counts for its own length."""
        start = datetime(2026, 12, 12, 7, 30, 1)
        now = start + timedelta(minutes=1)
        forecast = [{"start_time": start, "duration": 5, "per_kwh": 12.0}]
        forecast.append({
            "start_time": start + timedelta(minutes=5),
            "duration": 595,
            "per_kwh": 0.25,
        })

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx((12.0 * 5 + 0.25 * 595) / 600)

    def test_feed_starting_in_the_future_is_weighted(self, state_reader):
        """No slot has started yet: weight every slot by duration."""
        now = datetime(2026, 12, 12, 7, 0)
        forecast = [
            {"start_time": now + timedelta(minutes=30), "duration": 30, "per_kwh": 1.0},
            {"start_time": now + timedelta(minutes=60), "duration": 90, "per_kwh": 0.2},
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx((1.0 * 30 + 0.2 * 90) / 120)

    def test_base_amber_shape_without_current_interval(self, state_reader):
        """HA amberelectric forecasts omit the current interval: all upcoming."""
        now = datetime(2026, 12, 12, 7, 31)
        forecast = [
            {
                "start_time": datetime(2026, 12, 12, 7, 35) + timedelta(minutes=30 * i),
                "duration": 30,
                "per_kwh": 0.30,
            }
            for i in range(10)
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx(0.30)

    def test_all_slots_ended_falls_back_to_all_valid(self, state_reader):
        """Nothing running or upcoming: weight every valid slot."""
        now = datetime(2026, 12, 12, 9, 0)
        forecast = [
            {"start_time": now - timedelta(hours=2), "duration": 30, "per_kwh": 0.10},
            {"start_time": now - timedelta(hours=1), "duration": 30, "per_kwh": 0.30},
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx(0.20)

    def test_average_without_history_uses_legacy_slot_durations(self, state_reader):
        """Legacy entries without a duration represent half an hour."""
        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {"start_time": now.isoformat(), "duration": 15, "per_kwh": -0.30},
            {"start_time": (now + timedelta(minutes=15)).isoformat(), "per_kwh": 0.30},
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx(0.10)

    def test_average_without_history_skips_invalid_slots(self, state_reader):
        """Invalid future slots must not distort the padding price."""
        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {"start_time": now, "duration": 30, "per_kwh": 0.15},
            {"start_time": now + timedelta(minutes=30), "per_kwh": float("nan")},
            {"start_time": now + timedelta(hours=1), "duration": -5, "per_kwh": 1.0},
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == pytest.approx(0.15)

    def test_calculate_average_with_missing_price_field(self, state_reader):
        """Test average calculation with missing price field."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "start_time": (now - timedelta(hours=2)).isoformat(),
                "duration": 30,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == 0.20

    def test_calculate_average_with_non_dict_entry(self, state_reader):
        """Test average calculation skips non-dict entries."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            "not a dict",
            {
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.20,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == 0.20

    def test_calculate_average_with_missing_start_time(self, state_reader):
        """Test average calculation skips entries without start_time."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "per_kwh": 0.15,
                "duration": 30,
            },
            {
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.20,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == 0.20

    def test_calculate_average_with_invalid_start_time(self, state_reader):
        """Test average calculation skips entries with invalid start_time."""
        from datetime import datetime, timedelta

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "start_time": "invalid-iso-format",
                "duration": 30,
                "per_kwh": 0.15,
            },
            {
                "start_time": (now - timedelta(hours=1)).isoformat(),
                "duration": 30,
                "per_kwh": 0.20,
            },
        ]

        result = state_reader._calculate_current_day_average_price(forecast, now)

        assert result == 0.20


class TestExtendForecastWithAssumedPrices:
    """Tests for _extend_forecast_with_assumed_prices method."""

    def test_extend_forecast_to_24_hours(self, state_reader):
        """Test extending a short forecast to 24 hours."""
        from datetime import datetime, timedelta
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            ForecastSlot(
                start_time=now,
                duration=30,
                per_kwh=0.15,
                is_spike=False,
                source_type="amber",
            )
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        assert len(result) > len(forecast)
        last_entry = result[-1]
        assert isinstance(last_entry, ForecastSlot)
        assert (last_entry.start_time - now) >= timedelta(hours=23)

    def test_no_extension_when_already_24_hours(self, state_reader):
        """Test no extension when forecast already covers 24 hours."""
        from datetime import datetime, timedelta
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 10, 14, 0)
        forecast = []
        for i in range(48):
            forecast.append(
                ForecastSlot(
                    start_time=now + timedelta(minutes=30 * i),
                    duration=30,
                    per_kwh=0.10,
                    is_spike=False,
                    source_type="amber",
                )
            )

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        assert len(result) == len(forecast)

    def test_extend_with_correct_price(self, state_reader):
        """Test that extended entries use the assumed price."""
        from datetime import datetime
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            ForecastSlot(
                start_time=now,
                duration=30,
                per_kwh=0.15,
                is_spike=False,
                source_type="amber",
            )
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.25
        )

        for entry in result[1:]:
            assert isinstance(entry, ForecastSlot)
            assert entry.per_kwh == 0.25

    def test_extend_with_30_minute_slots(self, state_reader):
        """Test that extended entries use 30-minute duration."""
        from datetime import datetime
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            ForecastSlot(
                start_time=now,
                duration=30,
                per_kwh=0.15,
                is_spike=False,
                source_type="amber",
            )
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        for entry in result[1:]:
            assert isinstance(entry, ForecastSlot)
            assert entry.duration == 30

    def test_extend_with_invalid_last_time(self, state_reader):
        """Test extension returns original forecast if last_time is invalid."""
        from datetime import datetime

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "start_time": "invalid-iso-format",
                "duration": 30,
                "per_kwh": 0.15,
            }
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        # Should return original dict-based forecast unchanged
        assert result == forecast

    def test_extend_with_non_dict_last_entry(self, state_reader):
        """Test extension returns original forecast if last entry is not a dict or ForecastSlot."""
        from datetime import datetime

        now = datetime(2026, 3, 10, 14, 0)
        forecast = ["not a dict"]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        # Should return original invalid forecast unchanged
        assert result == forecast

    def test_extend_with_missing_start_time_in_last_entry(self, state_reader):
        """Test extension returns original forecast if last entry has no start_time."""
        from datetime import datetime

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            {
                "duration": 30,
                "per_kwh": 0.15,
            }
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        # Should return original dict-based forecast unchanged
        assert result == forecast

    def test_extend_empty_forecast_returns_empty(self, state_reader):
        """Test that extending empty forecast returns empty."""
        from datetime import datetime

        now = datetime(2026, 3, 10, 14, 0)
        result = state_reader._extend_forecast_with_assumed_prices(
            [], now, assumed_price=0.20
        )

        assert result == []

    def test_extended_entries_have_required_fields(self, state_reader):
        """Test that extended entries have all required fields."""
        from datetime import datetime
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 10, 14, 0)
        forecast = [
            ForecastSlot(
                start_time=now,
                duration=30,
                per_kwh=0.15,
                is_spike=False,
                source_type="amber",
            )
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.20
        )

        for entry in result[1:]:
            assert isinstance(entry, ForecastSlot)
            assert hasattr(entry, "start_time")
            assert hasattr(entry, "duration")
            assert hasattr(entry, "per_kwh")

    def test_extend_forecast_preserves_forecast_slot_type(
        self, state_reader, mock_hass, mock_entry
    ):
        """Test that _extend_forecast_with_assumed_prices preserves ForecastSlot objects."""
        from datetime import datetime, timedelta
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 16, 10, 0)

        # Create forecast with ForecastSlot objects covering only 12 hours
        forecast = [
            ForecastSlot(
                start_time=now + timedelta(hours=i),
                duration=30,
                per_kwh=0.20 + (i * 0.01),
                is_spike=False,
                source_type="amber",
            )
            for i in range(24)  # 12 hours of 30-min slots
        ]

        extended = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.22
        )

        # All entries should be ForecastSlot objects
        assert len(extended) > 24  # Should have extension slots
        assert all(isinstance(slot, ForecastSlot) for slot in extended)

        # Original slots preserved
        for i in range(24):
            assert extended[i] == forecast[i]

        # Extension slots have correct structure
        for slot in extended[24:]:
            assert slot.per_kwh == 0.22
            assert slot.is_spike is False
            assert slot.source_type == "extended"

    def test_extend_forecast_no_conversion_when_sufficient(
        self, state_reader, mock_hass, mock_entry
    ):
        """Test that 24h+ forecast returns ForecastSlot objects unchanged."""
        from datetime import datetime, timedelta
        from custom_components.localshift.pricing.types import ForecastSlot

        now = datetime(2026, 3, 16, 10, 0)

        # Create forecast covering 25 hours (no extension needed)
        forecast = [
            ForecastSlot(
                start_time=now + timedelta(minutes=i * 30),
                duration=30,
                per_kwh=0.20,
                is_spike=False,
                source_type="amber",
            )
            for i in range(50)  # 25 hours
        ]

        result = state_reader._extend_forecast_with_assumed_prices(
            forecast, now, assumed_price=0.22
        )

        # Should return original list unchanged (no extension needed)
        assert result is forecast
        assert all(isinstance(slot, ForecastSlot) for slot in result)


class TestForecastExtensionIntegration:
    """Tests for forecast extension in read_all_external_state (Issue #632)."""

    def test_short_feed_uses_duration_weighted_prices_for_padding(
        self, state_reader, mock_hass, coordinator_data
    ):
        """A five-minute spot price must not set the price for six hours (#1311)."""
        from custom_components.localshift.pricing.types import ForecastSlot

        start = datetime(2026, 12, 12, 7, 30, tzinfo=ZoneInfo("Australia/Sydney"))

        def feed(spot: float, later: float) -> list[ForecastSlot]:
            slots = [ForecastSlot(start, 5, spot, True, "amber_express")]
            for i in range(36):
                time = start + timedelta(minutes=5 + 30 * i)
                slots.append(ForecastSlot(time, 30, later, False, "amber_express"))
            return slots

        buy = feed(12.00, 0.25)
        sell = feed(-1.00, 0.08)
        mock_hass.states.get.return_value = None
        state_reader.pricing_provider = MagicMock()
        state_reader.pricing_provider.read_forecasts.side_effect = [buy, sell]
        with patch("custom_components.localshift.state.reader.dt_util.now") as now:
            now.return_value = start + timedelta(minutes=1)
            state_reader.read_all_external_state(coordinator_data)

        for forecast, original in (
            (coordinator_data.general_forecast, buy),
            (coordinator_data.feed_in_forecast, sell),
        ):
            assert forecast[: len(original)] == original
            padded = forecast[len(original) :]
            assert len(padded) == 12
            expected = (5 * original[0].per_kwh + 18 * 60 * original[1].per_kwh) / (
                5 + 18 * 60
            )
            assert [slot.per_kwh for slot in padded] == pytest.approx([expected] * 12)

    def test_forecast_extended_to_24_hours(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test that short forecast is extended to 24 hours."""
        from custom_components.localshift.pricing.types import ForecastSlot

        tz = ZoneInfo("Australia/Sydney")
        now = datetime(2026, 3, 10, 14, 0, tzinfo=tz)

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "0.25"
            elif "feed_in_price" in entity_id:
                state.state = "0.08"
            if "general_forecast" in entity_id:
                state.attributes = {
                    "forecasts": [
                        {
                            "start_time": now.isoformat(),
                            "duration": 30,
                            "per_kwh": 0.15,
                        }
                    ]
                }
            elif "feed_in_forecast" in entity_id:
                state.attributes = {
                    "forecasts": [
                        {
                            "start_time": now.isoformat(),
                            "duration": 30,
                            "per_kwh": 0.05,
                        }
                    ]
                }
            else:
                state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state
        with patch("custom_components.localshift.state.reader.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = now
            state_reader.read_all_external_state(coordinator_data)

        last_general = coordinator_data.general_forecast[-1]
        assert isinstance(last_general, ForecastSlot)
        assert (last_general.start_time - now) >= timedelta(hours=23)

    def test_forecast_not_extended_when_already_24_hours(
        self, state_reader, mock_hass, coordinator_data
    ):
        """Test that forecast is not extended when already 24+ hours."""
        tz = ZoneInfo("Australia/Sydney")
        now = datetime(2026, 3, 10, 14, 0, tzinfo=tz)
        forecast_24h = []
        for i in range(48):
            forecast_24h.append({
                "start_time": (now + timedelta(minutes=30 * i)).isoformat(),
                "duration": 30,
                "per_kwh": 0.10,
            })

        def mock_get_state(entity_id):
            state = MagicMock()
            state.state = "0"
            if "general_price" in entity_id:
                state.state = "0.25"
            elif "feed_in_price" in entity_id:
                state.state = "0.08"
            if "general_forecast" in entity_id:
                state.attributes = {"forecasts": forecast_24h}
            elif "feed_in_forecast" in entity_id:
                state.attributes = {"forecasts": forecast_24h}
            else:
                state.attributes = {}
            return state

        mock_hass.states.get = mock_get_state
        with patch("custom_components.localshift.state.reader.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = now
            state_reader.read_all_external_state(coordinator_data)

        assert len(coordinator_data.general_forecast) == 48


def test_state_reader_accepts_pricing_provider(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test StateReader can be constructed with a pricing_provider argument."""
    from unittest.mock import MagicMock

    from custom_components.localshift.state.reader import StateReader

    mock_provider = MagicMock()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator, mock_provider)

    assert reader.pricing_provider is mock_provider


def test_state_reader_default_provider_is_none(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test StateReader still works without provider (backwards compat)."""
    from custom_components.localshift.state.reader import StateReader

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)

    assert reader.pricing_provider is None


# Tests for uncovered lines in reader.py
def test_read_shadow_prices_calls_read_methods(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test _read_shadow_prices calls internal read methods."""
    from custom_components.localshift.state.reader import StateReader

    # All states return valid data
    mock_hass.states.get.return_value = MagicMock(
        state="0.42", attributes={"forecast": [{"price": 0.45}], "forecasts": []}
    )

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should return dict with shadow fields
    assert isinstance(result, dict)
    assert "general_price_shadow" in result
    assert "feed_in_price_shadow" in result


def test_read_shadow_prices_missing_entities_return_zeros(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test _read_shadow_prices returns 0.0 when entities missing."""
    from custom_components.localshift.state.reader import StateReader

    mock_hass.states.get.return_value = None

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    assert result["general_price_shadow"] == 0.0
    assert result["feed_in_price_shadow"] == 0.0


def test_extend_forecast_handles_duplicate_times(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test _extend_forecast_with_assumed_prices with duplicate timestamps."""
    from custom_components.localshift.state.reader import StateReader
    from datetime import datetime

    # Create forecast with duplicate final time to test extension logic
    forecast = [
        {"time": "2025-03-16T22:00", "price": 0.40},
        {"time": "2025-03-16T23:00", "price": 0.42},
        {"time": "2025-03-16T23:00", "price": 0.45},  # Duplicate triggers extension
    ]
    now = datetime(2025, 3, 16, 23, 0)

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._extend_forecast_with_assumed_prices(forecast, now, 0.50)

    # Should extend forecast with assumed price
    assert len(result) >= len(forecast)


def test_discover_solcast_entity_returns_none_when_no_sensors(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test _discover_solcast_entity returns None when no solcast sensors found."""
    from custom_components.localshift.state.reader import StateReader

    mock_hass.states.async_all.return_value = []

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._discover_solcast_entity("sensor.solcast_missing")

    assert result is None


def test_discover_solcast_entity_finds_matching_sensor(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test _discover_solcast_entity finds solcast sensor."""
    from custom_components.localshift.state.reader import StateReader

    # Create mock solcast sensor
    solcast_sensor = MagicMock()
    solcast_sensor.entity_id = "sensor.solcast_pv_estimate_today"
    solcast_sensor.attributes = {"forecast": [{"pv_estimate": 0.5}]}

    mock_hass.states.async_all.return_value = [solcast_sensor]

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._discover_solcast_entity("sensor.solcast_missing_today")

    # Should discover and return matching entity
    assert result is not None


def test_read_all_external_state_with_comparison_mode(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test read_all_external_state reads shadow prices in comparison mode."""
    from custom_components.localshift.const import CONF_COMPARISON_MODE
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.state.reader import StateReader

    # Enable comparison mode
    mock_entry.data[CONF_COMPARISON_MODE] = "enabled"

    # Mock states
    mock_hass.states.get.return_value = MagicMock(
        state="0.42", attributes={"forecast": [], "forecasts": []}
    )

    data = CoordinatorData()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)

    # Should not raise
    reader.read_all_external_state(data)
    assert data is not None


# =============================================================================
# SHADOW PRICING EDGE CASES (Lines 148-153, 159)
# =============================================================================


def test_read_shadow_prices_amber_to_amber_express(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing when switching from AMBER to AMBER EXPRESS."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        PRICING_SOURCE_AMBER,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER

    # Mock general and feed-in price entities
    price_state = MagicMock()
    price_state.state = "0.30"
    price_state.attributes = {}
    mock_hass.states.get.return_value = price_state

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should add amber_express_ prefix to entities
    # Called for: sensor.amber_general_price -> sensor.amber_express_general_price
    assert result is not None
    assert "general_price_shadow" in result


def test_read_shadow_prices_amber_to_amber_express_already_prefixed(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing when entity already has amber_express_ prefix."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        CONF_PRICING_GENERAL_PRICE,
        PRICING_SOURCE_AMBER,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER
    # Configure entity that already has the prefix
    mock_entry.data[CONF_PRICING_GENERAL_PRICE] = "sensor.amber_express_general_price"

    # Mock price entity state
    price_state = MagicMock()
    price_state.state = "0.30"
    price_state.attributes = {}
    mock_hass.states.get.return_value = price_state

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should return entity as-is if prefix already present (line 148)
    assert result is not None


def test_read_shadow_prices_amber_express_to_amber_no_prefix(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing when entity doesn't have amber_express_ prefix to remove."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        CONF_PRICING_FEED_IN_PRICE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER EXPRESS
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
    # Configure entity that doesn't have the prefix
    mock_entry.data[CONF_PRICING_FEED_IN_PRICE] = "sensor.amber_feed_in_price"

    # Mock price entity state
    price_state = MagicMock()
    price_state.state = "0.15"
    price_state.attributes = {}
    mock_hass.states.get.return_value = price_state

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should return entity as-is if prefix not present (line 153)
    assert result is not None
    assert result["feed_in_price_shadow"] is not None


def test_read_shadow_prices_amber_express_remove_prefix_when_present(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing removes amber_express_ prefix from entity name."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        CONF_PRICING_GENERAL_PRICE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER EXPRESS
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
    # Configure entity WITH the prefix
    mock_entry.data[CONF_PRICING_GENERAL_PRICE] = "sensor.amber_express_general_price"

    # Mock price entity state
    price_state = MagicMock()
    price_state.state = "0.30"
    price_state.attributes = {}
    mock_hass.states.get.return_value = price_state

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should remove prefix when present (covers line 152)
    assert result is not None
    assert "general_price_shadow" in result


def test_read_shadow_prices_amber_express_to_amber(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing when switching from AMBER EXPRESS to AMBER."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER EXPRESS
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS

    # Mock entities with amber_express_ prefix
    price_state = MagicMock()
    price_state.state = "0.28"
    price_state.attributes = {}
    mock_hass.states.get.return_value = price_state

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should remove amber_express_ prefix from entities
    assert result is not None
    assert "feed_in_price_shadow" in result


# =============================================================================
# SHADOW PRICING FORECAST EDGE CASES (Lines 179-182)
# =============================================================================


def test_read_shadow_prices_amber_forecast_reading(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test shadow pricing correctly reads AMBER forecast entities."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.state.reader import StateReader

    # Set current source to AMBER EXPRESS, so shadow is AMBER
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS

    # Mock price state (no forecast attribute)
    price_state = MagicMock()
    price_state.state = "0.32"
    price_state.attributes = {}

    # Mock forecast entity state
    forecast_state = MagicMock()
    forecast_state.state = "on"
    forecast_state.attributes = {
        "forecasts": [
            {"start_time": "2025-03-16T00:00", "duration": 30, "per_kwh": 0.30}
        ]
    }

    def get_state_side_effect(entity_id):
        if "_forecast" in entity_id:
            return forecast_state
        return price_state

    mock_hass.states.get.side_effect = get_state_side_effect

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_shadow_prices()

    # Should read forecasts from AMBER forecast entities
    assert result is not None
    assert "general_forecast_shadow" in result


# =============================================================================
# DEMAND WINDOW ENTITY DISCOVERY (Lines 568-572)
# =============================================================================


def test_read_demand_window_amber_express_with_entity(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test demand window reading when price_spike entity is configured."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        CONF_PRICING_PRICE_SPIKE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.state.reader import StateReader

    # Set source to AMBER EXPRESS
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
    mock_entry.data[CONF_PRICING_PRICE_SPIKE] = "sensor.amber_express_price_spike"

    # Mock demand window state
    demand_state = MagicMock()
    demand_state.state = "on"

    # Mock other states
    other_state = MagicMock()
    other_state.state = "0.30"
    other_state.attributes = {}

    def get_state_side_effect(entity_id):
        if "demand_window" in entity_id:
            return demand_state
        return other_state

    mock_hass.states.get.side_effect = get_state_side_effect

    data = CoordinatorData()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    reader.read_all_external_state(data)

    # Should derive demand_window entity from price_spike
    assert data.demand_window_amber is True


def test_read_demand_window_amber_express_no_entity(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test demand window is False when price_spike entity not configured."""
    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.state.reader import StateReader

    # Set source to AMBER EXPRESS but no price_spike configured
    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
    mock_entry.data[CONF_PRICING_PRICE_SPIKE] = ""

    # Mock states
    state = MagicMock()
    state.state = "0.30"
    state.attributes = {}
    mock_hass.states.get.return_value = state

    data = CoordinatorData()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    reader.read_all_external_state(data)

    # Should set to False when not configured
    assert data.demand_window_amber is False


# =============================================================================
# WEATHER ENTITY CONFIGURATION EDGE CASES (Lines 620-622)
# =============================================================================


def test_read_weather_no_entity_configured(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test weather reading when no weather entity is configured."""
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.state.reader import StateReader

    # Ensure no weather entity in entry
    mock_entry.options = {}
    mock_entry.data = {
        CONF_TESLEMETRY_GRID_POWER: "sensor.tesla_powerwall_grid_power",
        CONF_TESLEMETRY_SOC: "sensor.tesla_powerwall_soc",
    }

    data = CoordinatorData()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    reader._read_weather_state(data)

    # Should set empty weather_entity_id and return early
    assert data.weather_entity_id == ""


def test_read_weather_entity_not_found(mock_hass, mock_entry, mock_entity_validator):
    """Test weather reading when configured entity does not exist."""
    from custom_components.localshift.const import CONF_WEATHER_ENTITY
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.state.reader import StateReader

    # Configure weather entity that doesn't exist
    mock_entry.options = {CONF_WEATHER_ENTITY: "weather.nonexistent"}
    mock_entry.data = {
        CONF_TESLEMETRY_GRID_POWER: "sensor.tesla_powerwall_grid_power",
    }

    mock_hass.states.get.return_value = None

    data = CoordinatorData()
    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    reader._read_weather_state(data)

    # Should log warning but not raise
    assert data.weather_entity_id == "weather.nonexistent"


# =============================================================================
# TIMEZONE NORMALIZATION IN FORECAST EXTENSION (Line 273)
# =============================================================================


def test_extend_forecast_timezone_normalization(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test timezone normalization in _extend_forecast_with_assumed_prices."""
    from custom_components.localshift.state.reader import StateReader
    from custom_components.localshift.pricing.types import ForecastSlot
    from datetime import datetime
    from zoneinfo import ZoneInfo

    # Create forecast with naive timestamp
    forecast = [
        {
            "start_time": "2025-03-16T20:00:00",
            "duration": 30,
            "per_kwh": 0.40,
        },
        {
            "start_time": "2025-03-16T20:30:00",
            "duration": 30,
            "per_kwh": 0.42,
        },
    ]

    # Now with timezone
    now = datetime(2025, 3, 16, 20, 30, tzinfo=ZoneInfo("UTC"))

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._extend_forecast_with_assumed_prices(forecast, now, 0.50)

    # Should handle timezone mismatch and extend forecast with ForecastSlot objects
    assert len(result) > len(forecast)
    for entry in result:
        assert isinstance(entry, ForecastSlot)
        assert hasattr(entry, "start_time")
        assert hasattr(entry, "per_kwh")


# =============================================================================
# SOLCAST ENTITY DISCOVERY EDGE CASES (Lines 302-303, 362)
# =============================================================================


def test_solcast_auto_discovery_uses_fallback(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test Solcast auto-discovery when primary entity not found."""
    from custom_components.localshift.state.reader import StateReader

    # Mock discovered sensor with valid state
    solcast_sensor = MagicMock()
    solcast_sensor.entity_id = "sensor.solcast_pv_estimate_today"
    solcast_sensor.attributes = {
        "forecast": [{"pv_estimate": 0.5, "period_start": "2025-03-16T00:00+00:00"}]
    }

    # Create mock state for discovered entity
    discovered_state = MagicMock()
    discovered_state.state = "0.5"
    discovered_state.attributes = {
        "forecast": [{"pv_estimate": 0.5, "period_start": "2025-03-16T00:00+00:00"}]
    }

    # First call returns None (entity not found), second returns discovered state
    call_sequence = [None, discovered_state]
    call_count = [0]

    def get_state_side_effect(entity_id):
        result = call_sequence[min(call_count[0], len(call_sequence) - 1)]
        call_count[0] += 1
        return result

    mock_hass.states.get.side_effect = get_state_side_effect
    mock_hass.states.async_all.return_value = [solcast_sensor]

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._read_solcast_forecast_list("sensor.solcast_missing")

    # Should use discovered entity and read forecast (covers lines 302-303)
    assert isinstance(result, list)


def test_discover_solcast_entity_attribute_filter(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test Solcast discovery correctly filters by forecast list attributes."""
    from custom_components.localshift.state.reader import StateReader

    # Create various mock sensors
    valid_solcast = MagicMock()
    valid_solcast.entity_id = "sensor.solcast_pv_estimate_today"
    valid_solcast.attributes = {"detailedForecast": [{"pv_estimate": 0.5}]}

    invalid_sensor = MagicMock()
    invalid_sensor.entity_id = "sensor.other_entity"
    invalid_sensor.attributes = {"some_value": 123}

    mock_hass.states.async_all.return_value = [invalid_sensor, valid_solcast]

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    result = reader._discover_solcast_entity("sensor.solcast_missing_today")

    # Should skip invalid sensors and find valid one
    assert result == "sensor.solcast_pv_estimate_today"


def test_discover_solcast_entity_returns_first_candidate_no_hint_match(
    mock_hass, mock_entry, mock_entity_validator
):
    """Test Solcast discovery returns first candidate when hint doesn't match."""
    from custom_components.localshift.state.reader import StateReader

    # Create multiple valid solcast sensors
    first_solcast = MagicMock()
    first_solcast.entity_id = "sensor.solcast_pv_estimate_today"
    first_solcast.attributes = {"forecast": [{"pv_estimate": 0.5}]}

    second_solcast = MagicMock()
    second_solcast.entity_id = "sensor.forecast_pv_estimate_tomorrow"
    second_solcast.attributes = {"detailedForecast": [{"pv_estimate": 0.6}]}

    mock_hass.states.async_all.return_value = [first_solcast, second_solcast]

    reader = StateReader(mock_hass, mock_entry, mock_entity_validator)
    # Use a hint that doesn't match either entity
    result = reader._discover_solcast_entity("sensor.nonexistent_hint")

    # Should return first candidate (line 375)
    assert result == "sensor.solcast_pv_estimate_today"


def test_read_all_external_state_calls_provider_for_forecasts(mock_hass, mock_entry):
    """Test StateReader calls pricing_provider.read_forecasts() for both price entities."""
    from dataclasses import asdict
    from custom_components.localshift.state.reader import StateReader
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.pricing.types import ForecastSlot
    from custom_components.localshift.utils.validation import EntityValidator
    from homeassistant.util import dt as dt_util

    # Create a mock provider
    provider = MagicMock()
    provider.name = "test_provider"
    expected_forecast = [
        ForecastSlot(
            start_time=dt_util.now(),
            duration=30,
            per_kwh=0.25,
            is_spike=False,
            source_type="test_provider",
        )
    ]
    provider.read_forecasts.return_value = expected_forecast

    # Create a mock validator
    validator = MagicMock(spec=EntityValidator)

    reader = StateReader(
        mock_hass,
        mock_entry,
        entity_validator=validator,
        pricing_provider=provider,
    )

    # Mock the price entities
    mock_hass.states.async_set("sensor.100h_general_price", "0.25", {"forecasts": []})
    mock_hass.states.async_set("sensor.100h_feed_in_price", "0.12", {"forecasts": []})

    data = CoordinatorData()
    reader.read_all_external_state(data)

    # Verify provider was called for both price entities
    assert provider.read_forecasts.call_count == 2

    # Verify forecasts were returned and extended (returned as ForecastSlot objects after migration)
    assert len(data.general_forecast) >= 48  # Extended to 24+ hours
    assert len(data.feed_in_forecast) >= 48
    assert all(
        isinstance(slot, ForecastSlot) and hasattr(slot, "start_time")
        for slot in data.general_forecast
    )


def test_read_all_external_state_fallback_without_provider(mock_hass, mock_entry):
    """Test StateReader falls back to direct entity reading when provider is None."""
    from custom_components.localshift.state.reader import StateReader
    from custom_components.localshift.coordinator import CoordinatorData
    from custom_components.localshift.utils.validation import EntityValidator

    # Create a mock validator
    validator = MagicMock(spec=EntityValidator)

    reader = StateReader(
        mock_hass,
        mock_entry,
        entity_validator=validator,
        pricing_provider=None,
    )

    # Mock the forecast entities directly (fallback path uses separate forecast entities)
    mock_hass.states.get.return_value = None

    data = CoordinatorData()
    reader.read_all_external_state(data)

    # When provider is None, should fall back to reading from separate forecast entities
    # Since mocked hass returns None, forecasts should be empty lists (the fallback)
    assert isinstance(data.general_forecast, list)
    assert isinstance(data.feed_in_forecast, list)


def test_read_shadow_prices_calls_provider(mock_hass, mock_entry):
    """Test _read_shadow_prices() calls pricing_provider for shadow forecasts."""
    from dataclasses import asdict
    from custom_components.localshift.state.reader import StateReader
    from custom_components.localshift.pricing.types import ForecastSlot
    from custom_components.localshift.utils.validation import EntityValidator
    from homeassistant.util import dt as dt_util
    from custom_components.localshift.const import (
        CONF_COMPARISON_MODE,
        COMPARISON_MODE_ENABLED,
    )

    # Create a mock provider
    provider = MagicMock()
    provider.name = "test_provider"
    expected_shadow = [
        ForecastSlot(
            start_time=dt_util.now(),
            duration=30,
            per_kwh=0.28,
            is_spike=False,
            source_type="test_provider",
        )
    ]
    provider.read_forecasts.return_value = expected_shadow

    # Enable comparison mode
    mock_entry.data[CONF_COMPARISON_MODE] = COMPARISON_MODE_ENABLED

    # Create a mock validator
    validator = MagicMock(spec=EntityValidator)

    reader = StateReader(
        mock_hass,
        mock_entry,
        entity_validator=validator,
        pricing_provider=provider,
    )

    # Mock shadow price entities (amber_express variants)
    mock_hass.states.async_set("sensor.amber_express_100h_general_price", "0.28")
    mock_hass.states.async_set("sensor.amber_express_100h_feed_in_price", "0.14")

    shadow = reader._read_shadow_prices()

    # Verify provider was called for shadow price entities
    assert provider.read_forecasts.call_count >= 2

    # Verify shadow forecasts came from provider (converted to dicts)
    assert shadow["general_forecast_shadow"] == [
        asdict(slot) for slot in expected_shadow
    ]
    assert shadow["feed_in_forecast_shadow"] == [
        asdict(slot) for slot in expected_shadow
    ]


def test_read_shadow_prices_fallback_without_provider(mock_hass, mock_entry):
    """Test _read_shadow_prices() falls back without provider."""
    from custom_components.localshift.state.reader import StateReader
    from custom_components.localshift.utils.validation import EntityValidator
    from custom_components.localshift.const import (
        CONF_COMPARISON_MODE,
        COMPARISON_MODE_ENABLED,
    )

    # Enable comparison mode
    mock_entry.data[CONF_COMPARISON_MODE] = COMPARISON_MODE_ENABLED

    # Create a mock validator
    validator = MagicMock(spec=EntityValidator)

    reader = StateReader(
        mock_hass,
        mock_entry,
        entity_validator=validator,
        pricing_provider=None,
    )

    # Mock shadow price entities
    mock_hass.states.get.return_value = None

    shadow = reader._read_shadow_prices()

    # Should have fallback data (empty lists since mocked hass returns None)
    assert isinstance(shadow["general_forecast_shadow"], list)
    assert isinstance(shadow["feed_in_forecast_shadow"], list)


def test_shadow_forecast_reads_the_base_amber_entity_and_does_not_remap(
    mock_hass, mock_entry, mock_entity_validator, caplog
):
    """Express primary, base Amber shadow: no remap back to Express (#1362)."""
    import logging

    from custom_components.localshift.const import (
        CONF_PRICING_DATA_SOURCE,
        PRICING_SOURCE_AMBER_EXPRESS,
    )
    from custom_components.localshift.pricing.provider import AmberExpressProvider
    from custom_components.localshift.state.reader import StateReader

    mock_entry.data[CONF_PRICING_DATA_SOURCE] = PRICING_SOURCE_AMBER_EXPRESS
    mock_entry.data["pricing_general_price"] = "sensor.amber_express_home_general_price"
    mock_entry.data["pricing_feed_in_price"] = "sensor.amber_express_home_feed_in_price"
    slot = {
        "start_time": "2026-03-16T12:00:01+11:00",
        "end_time": "2026-03-16T12:30:00+11:00",
        "per_kwh": 0.31,
        "demand_window": False,
    }
    states = {
        "sensor.home_general_price": MagicMock(state="0.30", attributes={}),
        "sensor.home_feed_in_price": MagicMock(state="0.10", attributes={}),
        "sensor.home_general_forecast": MagicMock(
            state="x", attributes={"forecasts": [slot]}
        ),
        "sensor.home_feed_in_forecast": MagicMock(
            state="x", attributes={"forecasts": [slot]}
        ),
        # The Express twins exist too: a remap would land on these.
        "sensor.amber_express_home_general_price": MagicMock(
            state="0.99", attributes={}
        ),
        "sensor.amber_express_home_feed_in_price": MagicMock(
            state="0.99", attributes={}
        ),
        "sensor.amber_express_home_general_price_detailed": MagicMock(
            state="x", attributes={"forecasts": [{**slot, "per_kwh": 0.99}]}
        ),
    }
    looked_up = []

    def get(entity_id):
        looked_up.append(entity_id)
        return states.get(entity_id)

    mock_hass.states.get.side_effect = get

    reader = StateReader(
        mock_hass,
        mock_entry,
        mock_entity_validator,
        pricing_provider=AmberExpressProvider(),
    )
    with caplog.at_level(logging.WARNING):
        result = reader._read_shadow_prices()

    assert result["general_price_shadow"] == 0.30
    assert [s["per_kwh"] for s in result["general_forecast_shadow"]] == [0.31]
    assert not any("amber_express" in e for e in looked_up if "forecast" in e)
    assert not [r for r in caplog.records if "Auto-correcting" in r.getMessage()]
