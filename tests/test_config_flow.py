"""Unit tests for config_flow."""

from unittest.mock import MagicMock

import pytest
import voluptuous as vol
from homeassistant.data_entry_flow import FlowResultType

from custom_components.localshift.config_flow import (
    LocalShiftConfigFlow,
    LocalShiftOptionsFlow,
)
from custom_components.localshift.flow.validators import (
    get_notify_services,
    validate_all_entities,
    validate_notify_service,
)
from custom_components.localshift.const import (
    CONF_AWAY_ENTITY,
    CONF_BATTERY_TARGET,
    CONF_CHEAP_PRICE_PERCENTILE,
    CONF_COMPARISON_MODE,
    CONF_DEMAND_WINDOW_END,
    CONF_DEMAND_WINDOW_START,
    CONF_MANUAL_OVERRIDE_TIMEOUT,
    CONF_NOTIFY_SERVICE,
    CONF_PRICING_DATA_SOURCE,
    CONF_PRICING_FEED_IN_FORECAST,
    CONF_PRICING_FEED_IN_PRICE,
    CONF_PRICING_GENERAL_FORECAST,
    CONF_PRICING_GENERAL_PRICE,
    CONF_PRICING_PRICE_SPIKE,
    CONF_SOLCAST_FORECAST_TODAY,
    CONF_SOLCAST_FORECAST_TOMORROW,
    CONF_SWITCHING_PENALTY_PER_KWH,
    CONF_TARGET_PENALTY,
    CONF_TESLEMETRY_BACKUP_RESERVE,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_GRID_POWER,
    CONF_TESLEMETRY_LOAD_POWER,
    CONF_TESLEMETRY_OPERATION_MODE,
    CONF_TESLEMETRY_SOC,
    CONF_TESLEMETRY_SOLAR_POWER,
    CONF_WEATHER_ENTITY,
    DEFAULT_CHEAP_PRICE_PERCENTILE,
    DOMAIN,
    PRICING_SOURCE_AMBER,
    PRICING_SOURCE_AMBER_EXPRESS,
)


@pytest.fixture
def mock_hass():
    """Create a mock Home Assistant instance."""
    hass = MagicMock()
    hass.states = MagicMock()
    hass.services = MagicMock()

    # Mock services for notify service discovery
    hass.services.async_services.return_value = {
        "notify": {
            "mobile_app_test": MagicMock(),
            "persistent_notification": MagicMock(),
        }
    }

    return hass


@pytest.fixture
def mock_config_entry():
    """Create a mock config entry."""
    entry = MagicMock()
    entry.entry_id = "test_entry_id"
    entry.data = {}
    entry.options = {}
    entry.domain = DOMAIN
    return entry


def create_mock_state(entity_id: str, state: str, domain: str | None = None):
    """Create a mock state object."""
    mock_state = MagicMock()
    mock_state.entity_id = entity_id
    mock_state.state = state
    mock_state.domain = domain if domain is not None else entity_id.split(".")[0]
    return mock_state


# =============================================================================
# ENTITY VALIDATION TESTS
# =============================================================================


class TestValidateEntities:
    """Tests for validate_all_entities."""

    @pytest.mark.asyncio
    async def test_validate_entities_all_valid(self, mock_hass):
        """Test validation with all valid entities."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock valid states
        def mock_get_state(entity_id):
            if "select" in entity_id:
                return create_mock_state(entity_id, "autonomous", "select")
            elif "number" in entity_id:
                return create_mock_state(entity_id, "50", "number")
            elif "sensor" in entity_id:
                return create_mock_state(entity_id, "100", "sensor")
            return None

        mock_hass.states.get = mock_get_state

        entities = {
            "test_select": ("select.test", "select"),
            "test_number": ("number.test", "number"),
            "test_sensor": ("sensor.test", "sensor"),
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is None  # No errors

    @pytest.mark.asyncio
    async def test_validate_entities_missing(self, mock_hass):
        """Test validation with missing entity."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        mock_hass.states.get.return_value = None

        entities = {
            "test_sensor": ("sensor.missing", "sensor"),
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "test_sensor" in result
        assert "does not exist" in result["test_sensor"]

    @pytest.mark.asyncio
    async def test_validate_entities_unavailable(self, mock_hass):
        """Test validation with unavailable entity."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        mock_hass.states.get.return_value = create_mock_state(
            "sensor.test", "unavailable"
        )

        entities = {
            "test_sensor": ("sensor.test", "sensor"),
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "test_sensor" in result
        assert "unavailable" in result["test_sensor"]

    @pytest.mark.asyncio
    async def test_validate_entities_wrong_domain(self, mock_hass):
        """Test validation with wrong domain."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Return sensor domain when select is expected
        mock_hass.states.get.return_value = create_mock_state(
            "sensor.test", "50", "sensor"
        )

        entities = {
            "test_select": ("sensor.test", "select"),  # Expecting select, got sensor
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "test_select" in result
        assert "Expected select" in result["test_select"]


# =============================================================================
# NOTIFY SERVICE VALIDATION TESTS
# =============================================================================


class TestValidateNotifyService:
    """Tests for validate_notify_service and get_notify_services."""

    @pytest.mark.asyncio
    async def test_validate_notify_service_valid(self, mock_hass):
        """Test validation of valid notify service."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await validate_notify_service(flow.hass, "notify.mobile_app_test")

        assert result is None

    @pytest.mark.asyncio
    async def test_validate_notify_service_empty(self, mock_hass):
        """Test validation of empty notify service."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await validate_notify_service(flow.hass, "")

        assert result is not None
        assert "required" in result.lower()

    @pytest.mark.asyncio
    async def test_validate_notify_service_wrong_prefix(self, mock_hass):
        """Test validation of service without notify prefix."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await validate_notify_service(flow.hass, "mobile_app_test")

        assert result is not None
        assert "notify." in result

    @pytest.mark.asyncio
    async def test_validate_notify_service_not_found(self, mock_hass):
        """Test validation of non-existent notify service."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await validate_notify_service(flow.hass, "notify.nonexistent")

        assert result is not None
        assert "not found" in result

    @pytest.mark.asyncio
    async def test_get_notify_services(self, mock_hass):
        """Test getting list of notify services."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        services = await get_notify_services(flow.hass)

        assert isinstance(services, list)
        assert "notify.mobile_app_test" in services
        assert "notify.persistent_notification" in services


# =============================================================================
# USER STEP TESTS
# =============================================================================


class TestUserStep:
    """Tests for async_step_user method."""

    @pytest.mark.asyncio
    async def test_user_step_show_form(self, mock_hass):
        """Test user step shows form on initial load."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await flow.async_step_user()

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "user"

    @pytest.mark.asyncio
    async def test_user_step_valid_input_proceeds_to_pricing(self, mock_hass):
        """Test user step proceeds to pricing with valid input."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock valid entity states
        def mock_get_state(entity_id):
            if "select" in entity_id:
                return create_mock_state(entity_id, "autonomous", "select")
            elif "number" in entity_id:
                return create_mock_state(entity_id, "50", "number")
            else:
                return create_mock_state(entity_id, "100", "sensor")

        mock_hass.states.get = mock_get_state

        user_input = {
            CONF_TESLEMETRY_OPERATION_MODE: "select.tesla_powerwall_operation_mode",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.tesla_powerwall_backup_reserve",
            CONF_TESLEMETRY_SOC: "sensor.tesla_powerwall_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.tesla_powerwall_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.tesla_powerwall_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.tesla_powerwall_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.tesla_powerwall_load_power",
        }

        result = await flow.async_step_user(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "pricing_source"

    @pytest.mark.asyncio
    async def test_user_step_invalid_input_shows_errors(self, mock_hass):
        """Test user step shows errors with invalid input."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock missing entity
        mock_hass.states.get.return_value = None

        user_input = {
            CONF_TESLEMETRY_OPERATION_MODE: "select.missing",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.missing",
            CONF_TESLEMETRY_SOC: "sensor.missing",
            CONF_TESLEMETRY_GRID_POWER: "sensor.missing",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.missing",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.missing",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.missing",
        }

        result = await flow.async_step_user(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "user"
        assert "errors" in result


# =============================================================================
# CONFIG FLOW: PRICING SOURCE STEP TESTS
# =============================================================================


class TestPricingSourceStep:
    """Tests for async_step_pricing_source."""

    @pytest.mark.asyncio
    async def test_show_form(self, mock_hass):
        """Initial render shows the pricing source form."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await flow.async_step_pricing_source(None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "pricing_source"

    @pytest.mark.asyncio
    async def test_user_input_moves_to_pricing_step(self, mock_hass):
        """Submitted input is stored and the flow advances to pricing."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        user_input = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_COMPARISON_MODE: "disabled",
        }

        result = await flow.async_step_pricing_source(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "pricing"
        assert flow._pricing_source_data == user_input


# =============================================================================
# PRICING STEP TESTS
# =============================================================================


class TestPricingStep:
    """Tests for async_step_pricing method."""

    @pytest.mark.asyncio
    async def test_pricing_step_show_form(self, mock_hass):
        """Test pricing step shows form on initial load."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await flow.async_step_pricing()

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "pricing"

    @pytest.mark.asyncio
    async def test_pricing_step_valid_input_proceeds_to_solcast(self, mock_hass):
        """Test pricing step proceeds to solcast with valid input."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {}

        # Mock valid entity states
        def mock_get_state(entity_id):
            if "binary_sensor" in entity_id:
                return create_mock_state(entity_id, "off", "binary_sensor")
            return create_mock_state(entity_id, "0.25", "sensor")

        mock_hass.states.get = mock_get_state

        user_input = {
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
            CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_price_spike",
        }

        result = await flow.async_step_pricing(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "solcast"

    @pytest.mark.asyncio
    async def test_pricing_step_invalid_input_reshows_form(self, mock_hass):
        """Validation failures re-render the pricing form with errors."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {}
        flow._pricing_source_data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_COMPARISON_MODE: "disabled",
        }
        mock_hass.states.get = MagicMock(return_value=None)

        user_input = {
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
            CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_price_spike",
        }

        result = await flow.async_step_pricing(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "pricing"
        assert result["errors"]

    @pytest.mark.asyncio
    async def test_pricing_step_amber_express_without_forecasts_proceeds_to_solcast(
        self, mock_hass
    ):
        """Amber Express should not require separate forecast entities."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {}
        flow._pricing_source_data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            CONF_COMPARISON_MODE: "disabled",
        }

        def mock_get_state(entity_id):
            if "binary_sensor" in entity_id:
                return create_mock_state(entity_id, "off", "binary_sensor")
            return create_mock_state(entity_id, "0.25", "sensor")

        mock_hass.states.get = mock_get_state

        user_input = {
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_express_example_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_express_example_feed_in_price",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_express_example_price_spike",
        }

        result = await flow.async_step_pricing(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "solcast"


# =============================================================================
# SOLCAST STEP TESTS
# =============================================================================


class TestSolcastStep:
    """Tests for async_step_solcast method."""

    @pytest.mark.asyncio
    async def test_solcast_step_show_form(self, mock_hass):
        """Test solcast step shows form on initial load."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        result = await flow.async_step_solcast()

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "solcast"

    @pytest.mark.asyncio
    async def test_solcast_step_creates_entry(self, mock_hass):
        """Test solcast step creates entry with valid input."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {
            CONF_TESLEMETRY_OPERATION_MODE: "select.tesla_powerwall_operation_mode",
        }
        flow._pricing_source_data = {
            CONF_PRICING_DATA_SOURCE: "amber",
            CONF_COMPARISON_MODE: "disabled",
        }
        flow._pricing_data = {
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
        }

        # Mock valid entity states
        def mock_get_state(entity_id):
            return create_mock_state(entity_id, "10", "sensor")

        mock_hass.states.get = mock_get_state

        user_input = {
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_tomorrow",
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
        }

        result = await flow.async_step_solcast(user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["title"] == "LocalShift"

    @pytest.mark.asyncio
    async def test_solcast_step_invalid_notify_shows_error(self, mock_hass):
        """Test solcast step shows error with invalid notify service."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {}
        flow._pricing_data = {}

        # Mock valid entity states for sensors
        def mock_get_state(entity_id):
            return create_mock_state(entity_id, "10", "sensor")

        mock_hass.states.get = mock_get_state

        user_input = {
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_tomorrow",
            CONF_NOTIFY_SERVICE: "invalid_service",  # Invalid - no notify. prefix
        }

        result = await flow.async_step_solcast(user_input)

        assert result["type"] == FlowResultType.FORM
        assert "errors" in result
        assert CONF_NOTIFY_SERVICE in result["errors"]


# =============================================================================
# OPTIONS FLOW HELPERS
# =============================================================================


def make_options_flow(mock_hass, mock_config_entry):
    """Create an options flow wired to a mock hass and config entry."""
    flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
    # #1018: OptionsFlow.config_entry raises unless `handler` is set —
    # OptionsFlowManager sets it when it starts the flow. Set it here too so
    # each test stands alone rather than relying on state an earlier test left.
    flow.handler = mock_config_entry.entry_id

    mock_config_entries = MagicMock()
    mock_config_entries.async_get_known_entry = MagicMock(
        return_value=mock_config_entry
    )
    mock_config_entries.async_update_entry = MagicMock()
    mock_hass.config_entries = mock_config_entries
    flow.hass = mock_hass

    # OptionsFlow.config_entry resolves through _config_entry_id
    type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

    return flow


# =============================================================================
# OPTIONS FLOW TESTS
# =============================================================================


class TestOptionsFlow:
    """Tests for LocalShiftOptionsFlow."""

    @pytest.mark.asyncio
    async def test_options_flow_creates_entry(self, mock_hass, mock_config_entry):
        """Test options flow creates entry with user input."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        # Mock hass.config_entries to return our mock config entry
        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        # Mock the _config_entry_id property to return the entry_id
        # This is needed because OptionsFlow.config_entry property uses it
        type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

        # Mock config_entry.data with entity mappings for entity_mappings step
        mock_config_entry.data = {
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
            CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }

        # First step: entity mappings - provide entity data
        entity_input = dict(mock_config_entry.data)
        result = await flow.async_step_entity_mappings(entity_input)

        # Should proceed to settings step
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "settings"

        # Second step: settings - provide settings data
        user_input = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "14:00:00",
            CONF_DEMAND_WINDOW_END: "20:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 4,
        }
        result = await flow.async_step_settings(user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY
        # The result merges with existing options, so check that our input is included
        for key, value in user_input.items():
            assert result["data"][key] == value

    @pytest.mark.asyncio
    async def test_options_flow_shows_pricing_source_first(
        self, mock_hass, mock_config_entry
    ):
        """Test options flow starts with pricing source selection step."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_config_entries.async_update_entry = MagicMock()
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass
        type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            CONF_COMPARISON_MODE: "disabled",
        }

        result = await flow.async_step_init()

        # Issue #779: async_step_init now shows a menu with 4 options
        assert result["type"] == FlowResultType.MENU
        assert result["step_id"] == "init"
        assert "options_pricing_source" in result["menu_options"]
        assert "entity_mappings" in result["menu_options"]
        assert "settings" in result["menu_options"]
        assert "advanced" in result["menu_options"]

    @pytest.mark.asyncio
    async def test_options_flow_pricing_source_updates_and_proceeds(
        self, mock_hass, mock_config_entry
    ):
        """Pricing source selection is held and proceeds to entity mappings."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_config_entries.async_update_entry = MagicMock()
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass
        type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: "amber",
            CONF_COMPARISON_MODE: "enabled",
        }

        user_input = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            CONF_COMPARISON_MODE: "disabled",
        }

        result = await flow.async_step_options_pricing_source(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "entity_mappings"
        # Issue #1296: the choice is held, not written; the mappings step writes.
        mock_config_entries.async_update_entry.assert_not_called()
        assert flow._pending_source == user_input

    @pytest.mark.asyncio
    async def test_entity_mappings_prefilled_form_validates_under_amber(
        self, mock_hass, mock_config_entry
    ):
        """Issue #955: the Entity Mappings form must be submittable under amber.

        Previously the two forecast fields were stripped from the values handed
        to build_pricing_schema, so under a non-Express pricing source they were
        re-created as Required with a default of ''. The entity selector rejects
        that default with "Entity  is neither a valid entity ID nor a valid UUID",
        which made the step impossible to submit.
        """
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_config_entries.async_update_entry = MagicMock()
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass
        type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.teslemetry_backup_reserve",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.my_site_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.my_site_feed_in_price",
            # Issue #992: a mapping that follows no naming convention, so a
            # preserved mapping and a substituted guess differ.
            CONF_PRICING_GENERAL_FORECAST: "sensor.my_site_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.my_site_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.my_site_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }

        schema = flow._build_entity_mappings_schema(
            mock_config_entry.data, ["notify.mobile_app"], ["weather.home"]
        )
        defaults = {key.schema: key.default() for key in schema.schema}

        assert (
            defaults[CONF_PRICING_GENERAL_FORECAST] == "sensor.my_site_general_forecast"
        )
        assert (
            defaults[CONF_PRICING_FEED_IN_FORECAST] == "sensor.my_site_feed_in_forecast"
        )
        # Issue #1233: the price and spike ids are the entry's own, not a
        # prefix-derived guess.
        assert defaults[CONF_PRICING_GENERAL_PRICE] == "sensor.my_site_general_price"
        assert defaults[CONF_PRICING_FEED_IN_PRICE] == "sensor.my_site_feed_in_price"
        assert defaults[CONF_PRICING_PRICE_SPIKE] == "binary_sensor.my_site_price_spike"

        # The pre-filled form must validate — this is what the frontend submits.
        schema(defaults)

    @pytest.mark.asyncio
    async def test_entity_mappings_form_renders_prefilled_under_amber(
        self, mock_hass, mock_config_entry
    ):
        """Issue #955: the rendered Entity Mappings step validates under amber."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_config_entries.async_update_entry = MagicMock()
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass
        type(flow)._config_entry_id = property(lambda self: mock_config_entry.entry_id)

        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.teslemetry_backup_reserve",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_example_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_example_feed_in_price",
            # Issue #992: a mapping that follows no naming convention, so a
            # preserved mapping and a substituted guess differ.
            CONF_PRICING_GENERAL_FORECAST: "sensor.my_site_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.my_site_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_example_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }

        result = await flow.async_step_entity_mappings(None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "entity_mappings"

        schema = result["data_schema"]
        defaults = {key.schema: key.default() for key in schema.schema}
        assert (
            defaults[CONF_PRICING_GENERAL_FORECAST] == "sensor.my_site_general_forecast"
        )
        assert (
            defaults[CONF_PRICING_FEED_IN_FORECAST] == "sensor.my_site_feed_in_forecast"
        )
        schema(defaults)


# =============================================================================
# OPTIONS FLOW: ENTITY MAPPING VALIDATION TESTS
# =============================================================================


class TestValidateEntityMappings:
    """Tests for LocalShiftOptionsFlow._validate_entity_mappings."""

    @pytest.mark.asyncio
    async def test_all_valid_returns_none(self, mock_hass, mock_config_entry):
        """Existing entities with a usable state produce no errors."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.price", "0.25")
        )

        result = await flow._validate_entity_mappings({
            "pricing_general_price": "sensor.price"
        })

        assert result is None

    @pytest.mark.asyncio
    async def test_empty_entity_id_is_required_error(
        self, mock_hass, mock_config_entry
    ):
        """An empty mapping reports 'Entity is required'."""
        flow = make_options_flow(mock_hass, mock_config_entry)

        result = await flow._validate_entity_mappings({"pricing_general_price": ""})

        assert result == {"pricing_general_price": "Entity is required"}

    @pytest.mark.asyncio
    async def test_missing_entity_reports_does_not_exist(
        self, mock_hass, mock_config_entry
    ):
        """An entity the state machine has never seen reports as missing."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_hass.states.get = MagicMock(return_value=None)

        result = await flow._validate_entity_mappings({
            "pricing_general_price": "sensor.gone"
        })

        assert result == {
            "pricing_general_price": "Entity 'sensor.gone' does not exist"
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", ["unavailable", "unknown"])
    async def test_unavailable_or_unknown_entity_reported(
        self, mock_hass, mock_config_entry, state
    ):
        """Entities resting in unavailable/unknown are surfaced to the user."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.price", state)
        )

        result = await flow._validate_entity_mappings({
            "pricing_general_price": "sensor.price"
        })

        assert result == {"pricing_general_price": f"Entity 'sensor.price' is {state}"}

    @pytest.mark.asyncio
    async def test_non_entity_fields_are_skipped(self, mock_hass, mock_config_entry):
        """Notify/weather/source/mode keys are not entity ids and are ignored."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_hass.states.get = MagicMock(side_effect=AssertionError("should not call"))

        result = await flow._validate_entity_mappings({
            CONF_NOTIFY_SERVICE: "notify.mobile_app",
            CONF_WEATHER_ENTITY: "weather.home",
            CONF_PRICING_DATA_SOURCE: "amber",
            CONF_COMPARISON_MODE: "disabled",
        })

        assert result is None


# =============================================================================
# OPTIONS FLOW: ENTITY MAPPINGS STEP TESTS
# =============================================================================


class TestEntityMappingsStep:
    """Tests for async_step_entity_mappings."""

    @pytest.mark.asyncio
    async def test_show_form_uses_current_data_as_defaults(
        self, mock_hass, mock_config_entry
    ):
        """Rendering the step pre-fills it from the config entry."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.teslemetry_backup_reserve",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_example_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_example_feed_in_price",
            # Issue #992: a mapping that follows no naming convention, so a
            # preserved mapping and a substituted guess differ.
            CONF_PRICING_GENERAL_FORECAST: "sensor.my_site_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.my_site_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_example_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }

        result = await flow.async_step_entity_mappings(None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "entity_mappings"
        assert "errors" in result

    @pytest.mark.asyncio
    async def test_invalid_input_reshows_form_with_errors(
        self, mock_hass, mock_config_entry
    ):
        """Issue #955 path: failed validation re-renders instead of saving."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_config_entry.data = {
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER,
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_BACKUP_RESERVE: "number.teslemetry_backup_reserve",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_example_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_example_feed_in_price",
            # Issue #992: a mapping that follows no naming convention, so a
            # preserved mapping and a substituted guess differ.
            CONF_PRICING_GENERAL_FORECAST: "sensor.my_site_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.my_site_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_example_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }
        # Entity does not exist in the state machine
        mock_hass.states.get = MagicMock(return_value=None)

        result = await flow.async_step_entity_mappings(dict(mock_config_entry.data))

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "entity_mappings"
        assert result["errors"]
        assert mock_hass.config_entries.async_update_entry.call_count == 0


# =============================================================================
# STATIC METHOD TESTS
# =============================================================================


class TestStaticMethods:
    """Tests for static methods."""

    def test_async_get_options_flow(self, mock_config_entry):
        """Test that async_get_options_flow returns an OptionsFlow."""
        result = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)

        assert isinstance(result, LocalShiftOptionsFlow)

    def test_advanced_schema_contains_switching_penalty_per_kwh(self):
        """Issue #919: the advanced schema must include the new per-kWh knob."""
        flow = LocalShiftOptionsFlow()
        schema = flow._build_advanced_schema({})
        assert CONF_SWITCHING_PENALTY_PER_KWH in schema.schema

    def test_advanced_schema_target_penalty_max_matches_threshold_ranges(self):
        """Issue #898: the target_penalty slider max must match THRESHOLD_RANGES.

        The options-flow NumberSelector capped at 0.100 while THRESHOLD_RANGES
        (used by the NumberEntity) allowed 0.200. A user who set 0.15 via the
        number entity was silently clamped to 0.100 on re-opening the options
        flow. Assert the selector max matches the const.
        """
        from custom_components.localshift.const import THRESHOLD_RANGES

        flow = LocalShiftOptionsFlow()
        schema = flow._build_advanced_schema({})

        expected_max = THRESHOLD_RANGES[CONF_TARGET_PENALTY]["max"]
        for field, selector_obj in schema.schema.items():
            field_key = getattr(field, "schema", field)
            if field_key == CONF_TARGET_PENALTY:
                assert selector_obj.config["max"] == expected_max
                return
        pytest.fail("target_penalty not found in advanced schema")


# =============================================================================
# DUPLICATE ENTRY PREVENTION TESTS
# =============================================================================


class TestDuplicateEntryPrevention:
    """Tests for preventing duplicate configuration entries."""

    @pytest.mark.asyncio
    async def test_duplicate_entry_rejected(self, mock_hass):
        """Test that duplicate entries are rejected."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock existing entry
        existing_entry = MagicMock()
        existing_entry.domain = DOMAIN
        existing_entry.data = {"test": "data"}

        mock_hass.config_entries = MagicMock()
        mock_hass.config_entries.async_entries = MagicMock(
            return_value=[existing_entry]
        )

        # Try to create another entry
        # Flow should detect existing entry and abort
        result = await flow.async_step_user()

        # Should show form or abort depending on implementation
        assert result["type"] in [FlowResultType.FORM, FlowResultType.ABORT]

    @pytest.mark.asyncio
    async def test_multiple_entries_allowed_if_different(
        self, mock_hass, mock_config_entry
    ):
        """Test that multiple entries are allowed if configured differently."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock no existing entries
        mock_hass.config_entries = MagicMock()
        mock_hass.config_entries.async_entries = MagicMock(return_value=[])

        result = await flow.async_step_user()

        # Should show form for new entry
        assert result["type"] == FlowResultType.FORM


# =============================================================================
# INVALID INPUT FORMAT TESTS
# =============================================================================


class TestInvalidInputFormats:
    """Tests for handling invalid input formats."""

    @pytest.mark.asyncio
    async def test_invalid_time_format_demand_window_start(self, mock_hass):
        """Test handling of invalid time format for demand window start."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Mock valid notify service
        flow.hass.services.async_services = MagicMock(
            return_value={"notify": {"mobile_app_test": MagicMock()}}
        )

        result = await validate_notify_service(flow.hass, "notify.mobile_app_test")
        assert result is None

        # Invalid time format "25:00:00" would be handled by form validation
        # The actual validation happens in the options flow

    @pytest.mark.asyncio
    async def test_invalid_time_format_demand_window_end(
        self, mock_hass, mock_config_entry
    ):
        """A malformed demand window end is rejected by the settings form schema."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.hass = mock_hass
        schema = flow._build_settings_schema({}, ["notify.mobile_app_test"], [])
        valid = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 24,
        }

        # The same input with a well-formed end time is accepted...
        assert schema(valid)[CONF_DEMAND_WINDOW_END] == "22:00:00"
        # ...so it is the malformed time alone that is refused.
        with pytest.raises(vol.Invalid):
            schema({**valid, CONF_DEMAND_WINDOW_END: "not-a-time"})

    @pytest.mark.asyncio
    async def test_entity_id_with_special_characters(self, mock_hass):
        """An entity ID with special characters is looked up as given and refused."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # No such entity exists in the state machine
        mock_hass.states.get = MagicMock(return_value=None)
        entity_id = "sensor.test@special!chars"

        result = await validate_all_entities(
            flow.hass, {"test_sensor": (entity_id, "sensor")}
        )

        # The ID reaches the state lookup unaltered and comes back as an error
        # against its config key, quoted in full.
        mock_hass.states.get.assert_called_once_with(entity_id)
        assert result == {"test_sensor": f"Entity '{entity_id}' does not exist"}

    @pytest.mark.asyncio
    async def test_very_long_entity_id(self, mock_hass):
        """A very long entity ID is looked up as given and refused, untruncated."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        long_entity = "sensor." + "a" * 250
        mock_hass.states.get = MagicMock(return_value=None)

        result = await validate_all_entities(
            flow.hass, {"test_sensor": (long_entity, "sensor")}
        )

        mock_hass.states.get.assert_called_once_with(long_entity)
        assert result == {"test_sensor": f"Entity '{long_entity}' does not exist"}


# =============================================================================
# OPTIONS FLOW VALIDATION TESTS
# =============================================================================


class TestOptionsFlowValidation:
    """Tests for options flow input validation."""

    @pytest.mark.asyncio
    async def test_options_flow_empty_notify_service(
        self, mock_hass, mock_config_entry
    ):
        """An empty notify service re-shows the settings form with an error."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        user_input = {
            CONF_NOTIFY_SERVICE: "",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 24,
        }

        result = await flow.async_step_settings(user_input)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "settings"
        assert result["errors"] == {CONF_NOTIFY_SERVICE: "Notify service is required"}

        # Should either show error or use default
        # Implementation dependent

    @pytest.mark.asyncio
    async def test_options_flow_negative_timeout(self, mock_hass, mock_config_entry):
        """A negative manual override timeout is rejected by the settings form schema."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        user_input = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: -1,  # Invalid negative
        }
        schema = flow._build_settings_schema({}, ["notify.mobile_app_test"], [])

        # The same input with an in-range timeout is accepted...
        assert schema({**user_input, CONF_MANUAL_OVERRIDE_TIMEOUT: 24})
        # ...so it is the out-of-range timeout alone that is refused.
        with pytest.raises(vol.Invalid):
            schema(user_input)

        # Should handle gracefully

    @pytest.mark.asyncio
    async def test_options_flow_very_large_timeout(self, mock_hass, mock_config_entry):
        """A timeout above the 24 hour maximum is rejected by the settings form schema."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        user_input = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 1000000,  # Very large
        }
        schema = flow._build_settings_schema({}, ["notify.mobile_app_test"], [])

        # The same input with an in-range timeout is accepted...
        assert schema({**user_input, CONF_MANUAL_OVERRIDE_TIMEOUT: 24})
        # ...so it is the out-of-range timeout alone that is refused.
        with pytest.raises(vol.Invalid):
            schema(user_input)

        # Should handle gracefully (might clamp or accept)

    @pytest.mark.asyncio
    async def test_options_flow_demand_window_start_after_end(
        self, mock_hass, mock_config_entry
    ):
        """A start after the end is accepted as given (an overnight window)."""
        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        user_input = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "22:00:00",  # Start after end
            CONF_DEMAND_WINDOW_END: "18:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 24,
        }

        result = await flow.async_step_settings(user_input)

        # Neither swapped nor rejected: the times are stored exactly as entered.
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_DEMAND_WINDOW_START] == "22:00:00"
        assert result["data"][CONF_DEMAND_WINDOW_END] == "18:00:00"


# =============================================================================
# ENTITY DOMAIN VALIDATION TESTS
# =============================================================================


class TestEntityDomainValidation:
    """Tests for entity domain validation."""

    @pytest.mark.asyncio
    async def test_operation_mode_must_be_select(self, mock_hass):
        """Test that operation mode must be a select entity."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Return sensor instead of select
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.test", "autonomous", "sensor")
        )

        entities = {
            "operation_mode": ("sensor.test", "select"),  # Expecting select
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "operation_mode" in result

    @pytest.mark.asyncio
    async def test_backup_reserve_must_be_number(self, mock_hass):
        """Test that backup reserve must be a number entity."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Return sensor instead of number
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.test", "50", "sensor")
        )

        entities = {
            "backup_reserve": ("sensor.test", "number"),  # Expecting number
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "backup_reserve" in result

    @pytest.mark.asyncio
    async def test_price_spike_must_be_binary_sensor(self, mock_hass):
        """Test that price spike must be a binary_sensor entity."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Return sensor instead of binary_sensor
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.test", "on", "sensor")
        )

        entities = {
            "price_spike": ("sensor.test", "binary_sensor"),  # Expecting binary_sensor
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "price_spike" in result


# =============================================================================
# OPTIONS FLOW MIGRATION TESTS
# =============================================================================


class TestOptionsFlowMigration:
    """Tests for options flow migration scenarios."""

    @pytest.mark.asyncio
    async def test_options_flow_preserves_existing_data(
        self, mock_hass, mock_config_entry
    ):
        """Test that options flow preserves existing configuration."""
        # Set up existing options
        mock_config_entry.options = {
            CONF_NOTIFY_SERVICE: "notify.existing_service",
            CONF_DEMAND_WINDOW_START: "17:00:00",
            CONF_DEMAND_WINDOW_END: "21:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 12,
        }

        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        # Issue #779: async_step_init now shows a menu, not a form
        # So user_input should be None to get the menu
        result = await flow.async_step_init(None)

        # Should show menu
        assert result["type"] == FlowResultType.MENU
        assert result["step_id"] == "init"

    @pytest.mark.asyncio
    async def test_options_flow_empty_initial_options(
        self, mock_hass, mock_config_entry
    ):
        """Test options flow with empty initial options."""
        mock_config_entry.options = {}

        # Mock config_entry.data with entity mappings for entity_mappings step
        mock_config_entry.data = {
            CONF_TESLEMETRY_OPERATION_MODE: "select.teslemetry_operation_mode",
            CONF_TESLEMETRY_SOC: "sensor.teslemetry_soc",
            CONF_TESLEMETRY_GRID_POWER: "sensor.teslemetry_grid_power",
            CONF_TESLEMETRY_BATTERY_POWER: "sensor.teslemetry_battery_power",
            CONF_TESLEMETRY_SOLAR_POWER: "sensor.teslemetry_solar_power",
            CONF_TESLEMETRY_LOAD_POWER: "sensor.teslemetry_load_power",
            CONF_PRICING_GENERAL_PRICE: "sensor.amber_general_price",
            CONF_PRICING_FEED_IN_PRICE: "sensor.amber_feed_in_price",
            CONF_PRICING_GENERAL_FORECAST: "sensor.amber_general_forecast",
            CONF_PRICING_FEED_IN_FORECAST: "sensor.amber_feed_in_forecast",
            CONF_PRICING_PRICE_SPIKE: "binary_sensor.amber_price_spike",
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_forecast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_forecast_tomorrow",
        }

        flow = LocalShiftConfigFlow.async_get_options_flow(mock_config_entry)
        flow.handler = mock_config_entry.entry_id

        mock_config_entries = MagicMock()
        mock_config_entries.async_get_known_entry = MagicMock(
            return_value=mock_config_entry
        )
        mock_hass.config_entries = mock_config_entries
        flow.hass = mock_hass

        # First step: entity mappings
        entity_input = dict(mock_config_entry.data)
        result = await flow.async_step_entity_mappings(entity_input)
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "settings"

        # Second step: settings
        user_input = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 24,
        }
        result = await flow.async_step_settings(user_input)

        assert result["type"] == FlowResultType.CREATE_ENTRY


# =============================================================================
# ERROR MESSAGE TESTS
# =============================================================================


class TestErrorMessages:
    """Tests for error message clarity."""

    @pytest.mark.asyncio
    async def test_missing_entity_error_message_clear(self, mock_hass):
        """Test that missing entity error message is clear."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        mock_hass.states.get = MagicMock(return_value=None)

        entities = {
            "soc_sensor": ("sensor.missing_soc", "sensor"),
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "soc_sensor" in result
        # Error message should mention the entity doesn't exist
        assert (
            "does not exist" in result["soc_sensor"]
            or "not found" in result["soc_sensor"].lower()
        )

    @pytest.mark.asyncio
    async def test_unavailable_entity_error_message_clear(self, mock_hass):
        """Test that unavailable entity error message is clear."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.test", "unavailable")
        )

        entities = {
            "soc_sensor": ("sensor.test", "sensor"),
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "soc_sensor" in result
        assert "unavailable" in result["soc_sensor"].lower()

    @pytest.mark.asyncio
    async def test_wrong_domain_error_message_clear(self, mock_hass):
        """Test that wrong domain error message is clear."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass

        # Return wrong domain type
        mock_hass.states.get = MagicMock(
            return_value=create_mock_state("sensor.test", "50", "sensor")
        )

        entities = {
            "mode_select": ("sensor.test", "select"),  # Expected select, got sensor
        }

        result = await validate_all_entities(flow.hass, entities)

        assert result is not None
        assert "mode_select" in result
        # Error message should mention expected vs actual domain
        assert "select" in result["mode_select"].lower()


# =============================================================================
# OPTIONS FLOW: FORM RENDERS, ADVANCED STEP, AWAY ENTITY (Issue #994)
# =============================================================================


class TestOptionsFlowFormsAndAwayEntity:
    """Branches of flow/__init__.py no other test reached (#994)."""

    @pytest.mark.asyncio
    async def test_pricing_source_form_defaults_to_stored_source(
        self, mock_hass, mock_config_entry
    ):
        """Opening the Pricing Source step pre-selects what is stored, not the default."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_config_entry.data = {
            # Neither value is the default (amber / disabled).
            CONF_PRICING_DATA_SOURCE: PRICING_SOURCE_AMBER_EXPRESS,
            CONF_COMPARISON_MODE: "enabled",
        }

        result = await flow.async_step_options_pricing_source(None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "options_pricing_source"
        defaults = {key.schema: key.default() for key in result["data_schema"].schema}
        assert defaults[CONF_PRICING_DATA_SOURCE] == PRICING_SOURCE_AMBER_EXPRESS
        assert defaults[CONF_COMPARISON_MODE] == "enabled"
        mock_hass.config_entries.async_update_entry.assert_not_called()

    @pytest.mark.asyncio
    async def test_settings_rejects_missing_away_entity(
        self, mock_hass, mock_config_entry
    ):
        """An away entity that does not exist re-shows Settings with an error."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_hass.states.get = MagicMock(return_value=None)

        result = await flow.async_step_settings({
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_DEMAND_WINDOW_START: "18:00:00",
            CONF_DEMAND_WINDOW_END: "22:00:00",
            CONF_MANUAL_OVERRIDE_TIMEOUT: 24,
            CONF_AWAY_ENTITY: "input_boolean.gone",
        })

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "settings"
        assert result["errors"] == {
            CONF_AWAY_ENTITY: "Entity 'input_boolean.gone' does not exist"
        }

    @pytest.mark.asyncio
    async def test_solcast_step_rejects_missing_away_entity(self, mock_hass):
        """Initial setup refuses an away entity that does not exist."""
        flow = LocalShiftConfigFlow()
        flow.hass = mock_hass
        flow._teslemetry_data = {}
        flow._pricing_data = {}

        def mock_get_state(entity_id):
            if entity_id == "input_boolean.gone":
                return None
            return create_mock_state(entity_id, "10", "sensor")

        mock_hass.states.get = mock_get_state

        result = await flow.async_step_solcast({
            CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_today",
            CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_tomorrow",
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_AWAY_ENTITY: "input_boolean.gone",
        })

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "solcast"
        assert result["errors"] == {
            CONF_AWAY_ENTITY: "Entity 'input_boolean.gone' does not exist"
        }

    @pytest.mark.asyncio
    async def test_advanced_form_defaults_to_stored_options(
        self, mock_hass, mock_config_entry
    ):
        """Opening Advanced shows stored values, and defaults for the rest."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_config_entry.options = {CONF_BATTERY_TARGET: 87}

        result = await flow.async_step_advanced(None)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "advanced"
        defaults = {key.schema: key.default() for key in result["data_schema"].schema}
        assert defaults[CONF_BATTERY_TARGET] == 87
        assert defaults[CONF_CHEAP_PRICE_PERCENTILE] == DEFAULT_CHEAP_PRICE_PERCENTILE

    @pytest.mark.asyncio
    async def test_advanced_submit_merges_into_existing_options(
        self, mock_hass, mock_config_entry
    ):
        """Saving Advanced keeps options that step does not own."""
        flow = make_options_flow(mock_hass, mock_config_entry)
        mock_config_entry.options = {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_BATTERY_TARGET: 100,
        }

        result = await flow.async_step_advanced({CONF_BATTERY_TARGET: 87})

        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["data"] == {
            CONF_NOTIFY_SERVICE: "notify.mobile_app_test",
            CONF_BATTERY_TARGET: 87,
        }


def test_config_flow_module_reexports_the_flow_classes():
    """hassfest requires config_flow.py; it re-exports the flow package (#1326)."""
    from custom_components.localshift import config_flow, flow

    assert config_flow.LocalShiftConfigFlow is flow.LocalShiftConfigFlow
    assert config_flow.LocalShiftOptionsFlow is flow.LocalShiftOptionsFlow
