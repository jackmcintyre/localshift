"""Constants for the LocalShift integration."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

# -----------------------------------------------------------------------------
# Domain
# -----------------------------------------------------------------------------

DOMAIN = "localshift"

# -----------------------------------------------------------------------------
# Battery Modes (state machine states)
# -----------------------------------------------------------------------------


class BatteryMode(StrEnum):
    """Battery operating modes."""

    SELF_CONSUMPTION = "self_consumption"
    GRID_CHARGING = "grid_charging"
    BOOST_CHARGING = "boost_charging"
    SPIKE_DISCHARGE = "spike_discharge"
    PROACTIVE_EXPORT = "proactive_export"
    DEMAND_BLOCK = "demand_block"
    HOLD = "hold"
    MANUAL = "manual"

    @property
    def display_name(self) -> str:
        """Return a user-friendly display name for the mode."""
        names = {
            BatteryMode.SELF_CONSUMPTION: "Self Consumption",
            BatteryMode.GRID_CHARGING: "Grid Charging",
            BatteryMode.BOOST_CHARGING: "Boost Charging",
            BatteryMode.SPIKE_DISCHARGE: "Spike Discharge",
            BatteryMode.PROACTIVE_EXPORT: "Proactive Export",
            BatteryMode.DEMAND_BLOCK: "Demand Block",
            BatteryMode.HOLD: "Hold",
            BatteryMode.MANUAL: "Manual",
        }
        return names[self]


# Teslemetry export modes (select.allow_export options)
TESLEMETRY_EXPORT_PV_ONLY = "pv_only"
TESLEMETRY_EXPORT_BATTERY_OK = "battery_ok"

# Teslemetry power charge thresholds
CHARGE_RATE_GRID_KW = 3.3  # Grid charging rate (backup mode)
CHARGE_RATE_BOOST_KW = 5.0  # Boost charge rate (autonomous mode)
CHARGE_RATE_SOLAR_KW = 5.0  # Max solar-to-battery charge rate (inverter limit)

# Battery efficiencies (issue #987): the one definition the optimizer config, the SOC
# simulator, excess-solar sizing and the urgency window all read.
CHARGE_EFFICIENCY = 0.92  # Energy stored per kWh put into the battery
DISCHARGE_EFFICIENCY = 0.95  # Energy delivered per kWh taken out of the battery

# Tesla firmware (July 2025) silently resets backup reserve values 81-99% to 80%.
# Valid backup reserve values: 0-80% or 100%
BACKUP_RESERVE_MAX_VALID = (
    80  # Maximum reserve that Tesla firmware accepts in backup mode
)

# Powerwall capacity
BATTERY_CAPACITY_KWH = 13.5

# -----------------------------------------------------------------------------
# Consumption Prediction Settings
# -----------------------------------------------------------------------------

# History window for consumption profile calculation (4 weeks for better statistics)
HISTORY_WINDOW_DAYS = 28

# Issue #1331: every hourly load profile (combined, weekday/weekend, per day)
# weights each sample by 0.5 ** (age / half-life), so a heat spell that starts
# inside the 28-day window is not diluted by three weeks of mild days. 4 days
# chosen from a backtest over recorded load (scripts/backtest_load_forecast.py).
LOAD_RECENCY_HALF_LIFE_DAYS = 4.0
# Issue #1331: the day-of-week and weekday/weekend buckets (#679) are NOT used
# by the forecast. A 28-day hourly window gives each day-of-week bucket at most
# 4 samples (8 for weekend), so even recency-weighted they leave one or two
# effective values; the backtest shows they are noisier than the weighted
# combined profile (hot-week ratio 0.83 with them, 0.91 without; hourly shape
# error 46% vs 43% baseline). The buckets are still computed and the resolver
# is unchanged, so a longer window or finer data can switch this back to True.
LOAD_DAY_BUCKETS_ENABLED = False

# Minimum samples per hour before using profile-specific data
MIN_SAMPLES_PER_HOUR = 3

# Issue #679: per-day-of-week load profile fallback chain thresholds.
# Day-specific (Mon=0..Sun=6) bucket needs at least this many samples for the
# hour before it is trusted over the weekday/weekend aggregate.
#
# Issue #1006: both thresholds sit one row BELOW what a full window holds.
# Hourly statistics over HISTORY_WINDOW_DAYS give each (day, hour) cell at
# most HISTORY_WINDOW_DAYS // 7 = 4 samples and each weekend-aggregate hour at
# most 8. At 4 and 8 the thresholds equalled those ceilings, so one missing
# recorder row (restart, dropout, DST gap, an away hour) moved the hour to a
# coarser rung for the next four weeks. Keep them strictly below the ceiling
# if HISTORY_WINDOW_DAYS changes (tests/forecast/test_load.py enforces it).
MIN_SAMPLES_PER_DAY_HOUR = 3
# Weekday/weekend aggregate bucket needs at least this many samples for the
# hour before it is trusted over the global (combined) average.
MIN_SAMPLES_PER_AGGREGATE_HOUR = 6

# Away-mode consumption profile (docs/holiday-away/plan.md "What to build"
# item 2). Mirrors MIN_SAMPLES_PER_HOUR: an hour needs at least this many
# full-away-hour samples before the away profile is trusted for that hour.
MIN_AWAY_SAMPLES_PER_HOUR = 3

# Local hours (00:00-03:00) whose at-home mean seeds the away-mode overnight
# floor until enough away-hour samples accumulate for a real away profile.
AWAY_FLOOR_HOURS = (0, 1, 2)

# -----------------------------------------------------------------------------
# Config Flow Keys — Entity Selection (Step 1)
# -----------------------------------------------------------------------------

# Teslemetry entities
CONF_TESLEMETRY_OPERATION_MODE = "teslemetry_operation_mode"
CONF_TESLEMETRY_BACKUP_RESERVE = "teslemetry_backup_reserve"
CONF_TESLEMETRY_SOC = "teslemetry_soc"
CONF_MINIMUM_TARGET_SOC = "minimum_target_soc"
CONF_TESLEMETRY_GRID_POWER = "teslemetry_grid_power"
CONF_TESLEMETRY_BATTERY_POWER = "teslemetry_battery_power"
CONF_TESLEMETRY_SOLAR_POWER = "teslemetry_solar_power"
CONF_TESLEMETRY_LOAD_POWER = "teslemetry_load_power"
CONF_TESLEMETRY_ALLOW_EXPORT = "teslemetry_allow_export"
CONF_TESLEMETRY_ALLOW_CHARGING_FROM_GRID = "teslemetry_allow_charging_from_grid"
# Corroboration signals for Tesla override detection (Storm Watch / Grid Event / VPP)
CONF_TESLEMETRY_GRID_SERVICES = "teslemetry_grid_services"
CONF_TESLEMETRY_STORM_WATCH = "teslemetry_storm_watch"
# Issue #1097: Tesla's stored sell tariff, which decides whether autonomous
# mode exports. Not in the config flow; resolved through DEFAULT_ENTITY_IDS.
CONF_TESLEMETRY_SELL_TARIFF = "teslemetry_sell_tariff"

# Pricing entities
CONF_PRICING_GENERAL_PRICE = "pricing_general_price"
CONF_PRICING_FEED_IN_PRICE = "pricing_feed_in_price"
CONF_PRICING_GENERAL_FORECAST = "pricing_general_forecast"
CONF_PRICING_FEED_IN_FORECAST = "pricing_feed_in_forecast"
CONF_PRICING_PRICE_SPIKE = "pricing_price_spike"

# Pricing data source (Issue #300)
CONF_PRICING_DATA_SOURCE = "pricing_data_source"
CONF_COMPARISON_MODE = "comparison_mode"

# Pricing source options
PRICING_SOURCE_AMBER = "amber"
PRICING_SOURCE_AMBER_EXPRESS = "amber_express"

# Comparison mode options
COMPARISON_MODE_DISABLED = "disabled"
COMPARISON_MODE_ENABLED = "enabled"

# Solcast entities
CONF_SOLCAST_FORECAST_TODAY = "solcast_forecast_today"
CONF_SOLCAST_FORECAST_TOMORROW = "solcast_forecast_tomorrow"
CONF_SOLCAST_ACCURACY = "solcast_accuracy"  # Issue #778: Solcast v4.5.1 MAPE sensor

# Notification service
CONF_NOTIFY_SERVICE = "notify_service"

# Weather entity (for temperature-based consumption prediction)
CONF_WEATHER_ENTITY = "weather_entity"
DEFAULT_WEATHER_ENTITY = ""  # No default - user must configure

# Away entity: any on/off entity that is on while the house is empty
# (e.g. input_boolean.holiday_mode). Unset means no behaviour change.
CONF_AWAY_ENTITY = "away_entity"
DEFAULT_AWAY_ENTITY = ""

# Away reserve (docs/holiday-away/plan.md "What to build" item 4): the backup
# reserve (and planner discharge floor) held while away is active. Range
# 10-80; the Tesla firmware silently clamps 81-99 to 80
# (BACKUP_RESERVE_MAX_VALID), so the slider's own max matches that ceiling
# rather than allowing a value the hardware would rewrite underneath it.
CONF_LOAD_SHIFT_MARGIN = "load_shift_margin_kwh"
DEFAULT_LOAD_SHIFT_MARGIN = (
    1.0  # kWh left spare at window end before REDUCE_LOAD (#1390)
)
CONF_AWAY_RESERVE = "away_reserve"
DEFAULT_AWAY_RESERVE = 30
AWAY_RESERVE_MIN = 10

# Temperature thresholds for degree-day model
CONF_COOLING_THRESHOLD = "cooling_threshold"
CONF_HEATING_THRESHOLD = "heating_threshold"
DEFAULT_COOLING_THRESHOLD = 24.0  # °C - above this, cooling load increases
DEFAULT_HEATING_THRESHOLD = 18.0  # °C - below this, heating load increases

# Weather learning configuration
CONF_WEATHER_LEARNING_ENABLED = "weather_learning_enabled"
DEFAULT_WEATHER_LEARNING_ENABLED = True

# Manual override auto-clear timeout
CONF_MANUAL_OVERRIDE_TIMEOUT = "manual_override_timeout"

# Demand peak sensor (issue #1419). The meter and the rate have no default:
# with no meter the sensor is unknown, and with no rate no cost is shown.
CONF_GRID_IMPORT_METER = "grid_import_meter"  # cumulative grid import energy
CONF_DEMAND_RATE = "demand_rate"  # cents per kW per day
CONF_BILLING_RESET_DAY = "billing_reset_day"  # day of month the bill restarts
DEFAULT_BILLING_RESET_DAY = 1

# Pricing data source defaults (Issue #300)
DEFAULT_PRICING_DATA_SOURCE = PRICING_SOURCE_AMBER
DEFAULT_COMPARISON_MODE = COMPARISON_MODE_DISABLED

# -----------------------------------------------------------------------------
# Config Flow Keys — Default Entity IDs
# -----------------------------------------------------------------------------

DEFAULT_ENTITY_IDS = {
    CONF_TESLEMETRY_OPERATION_MODE: "select.my_home_operation_mode",
    CONF_TESLEMETRY_BACKUP_RESERVE: "number.my_home_backup_reserve",
    CONF_TESLEMETRY_SOC: "sensor.my_home_percentage_charged",
    CONF_TESLEMETRY_GRID_POWER: "sensor.my_home_grid_power",
    CONF_TESLEMETRY_BATTERY_POWER: "sensor.my_home_battery_power",
    CONF_TESLEMETRY_SOLAR_POWER: "sensor.my_home_solar_power",
    CONF_TESLEMETRY_LOAD_POWER: "sensor.my_home_load_power",
    CONF_TESLEMETRY_ALLOW_EXPORT: "select.my_home_allow_export",
    CONF_TESLEMETRY_ALLOW_CHARGING_FROM_GRID: "switch.my_home_allow_charging_from_grid",
    CONF_TESLEMETRY_GRID_SERVICES: "binary_sensor.my_home_grid_services_enabled",
    CONF_TESLEMETRY_STORM_WATCH: "binary_sensor.my_home_storm_watch_active",
    CONF_TESLEMETRY_SELL_TARIFF: "calendar.my_home_sell_tariff",
    CONF_PRICING_GENERAL_PRICE: "",  # Empty - discovered during config flow
    CONF_PRICING_FEED_IN_PRICE: "",  # Empty - discovered during config flow
    CONF_PRICING_GENERAL_FORECAST: "",  # Empty - discovered during config flow
    CONF_PRICING_FEED_IN_FORECAST: "",  # Empty - discovered during config flow
    CONF_PRICING_PRICE_SPIKE: "",  # Empty - discovered during config flow
    CONF_SOLCAST_FORECAST_TODAY: "sensor.solcast_pv_forecast_forecast_today",
    CONF_SOLCAST_FORECAST_TOMORROW: "sensor.solcast_pv_forecast_forecast_tomorrow",
    CONF_SOLCAST_ACCURACY: "sensor.solcast_pv_forecast_accuracy",  # Issue #778
    CONF_WEATHER_ENTITY: DEFAULT_WEATHER_ENTITY,
    CONF_PRICING_DATA_SOURCE: DEFAULT_PRICING_DATA_SOURCE,
    CONF_COMPARISON_MODE: DEFAULT_COMPARISON_MODE,
}

# -----------------------------------------------------------------------------
# Options Flow Keys — User-Configurable Thresholds
# -----------------------------------------------------------------------------

CONF_CHEAP_PRICE_PERCENTILE = "cheap_price_percentile"
CONF_MAX_PRECHARGE_PRICE = "max_pre_charge_price"
CONF_BATTERY_TARGET = "battery_target"
CONF_DEMAND_WINDOW_START = "demand_window_start"
CONF_DEMAND_WINDOW_END = "demand_window_end"
CONF_MIN_CYCLE_SAVING = "min_cycle_saving"
CONF_MIN_HOLD_SAVING = "min_hold_saving"
CONF_ALLOW_DW_ENTRY_UNDER_TARGET = "allow_dw_entry_under_target"
CONF_STALE_SOLAR_CONSERVATIVE = "stale_solar_conservative"
# Not an options-flow setting: the key under which the state of
# switch.localshift_demand_window_from_amber reaches the slot builder (#1104).
CONF_DEMAND_WINDOW_FROM_AMBER = "demand_window_from_amber"
CONF_STALE_SOLAR_CONFIDENCE_CEILING = "stale_solar_confidence_ceiling"
CONF_PRECHARGE_RUNWAY_MARGIN_MIN = "precharge_runway_margin_min"
CONF_EXPORT_PRICE_MARGIN = "export_price_margin"
# Not an options-flow setting: the key under which the state of
# switch.localshift_spike_discharge_enabled reaches the planner (issue #1120).
CONF_SPIKE_EXPORT_ENABLED = "spike_export_enabled"
# Likewise for switch.localshift_planner_knows_current_mode (issue #1158).
CONF_PLANNER_KNOWS_CURRENT_MODE = "planner_knows_current_mode"
CONF_OPTIMIZATION_MODE = "optimization_mode"
CONF_SWITCHING_PENALTY = "switching_penalty"
CONF_SWITCHING_PENALTY_PER_KWH = "switching_penalty_per_kwh"
CONF_TARGET_PENALTY = "target_penalty"
CONF_CHARGE_TAPER_START_PCT = "charge_taper_start_pct"
CONF_CHARGE_TAPER_MIN_FACTOR = "charge_taper_min_factor"

# Optimization mode options
OPTIMIZATION_MODE_SELF_CONSUMPTION = "self_consumption"
OPTIMIZATION_MODE_ARBITRAGE = "arbitrage"
OPTIMIZATION_MODE_OPTIONS = [
    OPTIMIZATION_MODE_SELF_CONSUMPTION,
    OPTIMIZATION_MODE_ARBITRAGE,
]

# Default values (matching YAML package)
DEFAULT_CHEAP_PRICE_PERCENTILE = 25  # percentile (e.g., 25th percentile)
DEFAULT_MAX_PRECHARGE_PRICE = 0.20  # $/kWh
DEFAULT_CHEAP_PRICE_DEADBAND = 0.03  # $/kWh
DEFAULT_FORECAST_LOOKAHEAD_HOURS = 2.0  # hours
DEFAULT_PRICE_SLOT_MINUTES = 30
DEFAULT_BATTERY_TARGET = 100  # %
DEFAULT_DEMAND_WINDOW_START = "15:00:00"
DEFAULT_DEMAND_WINDOW_END = "21:00:00"
DEFAULT_MANUAL_OVERRIDE_TIMEOUT = 4  # hours
DEFAULT_LOAD_DECAY_FACTOR = 0.8  # 20% reduction per hour for exponential decay
DEFAULT_LOAD_INITIAL_WEIGHT = (
    0.8  # Initial weight for current hour (80% recent, 20% historical)
)
DEFAULT_CURRENT_HOUR_INSTANTANEOUS_WEIGHT = (
    0.3  # 30% instantaneous for current hour blend (Issue #728)
)
DEFAULT_CURRENT_HOUR_RECENT_WEIGHT = (
    0.7  # 70% recent 1-hour average for current hour blend (Issue #728)
)
RECENT_LOAD_SHORT_WINDOW_SAMPLES = 3  # trailing 5-min stat means for the robust short-window median (~15 min) (Issue #826)
LOAD_FORECAST_CEILING_FACTOR = 3.0  # per-slot forecast may not exceed this multiple of the home's historical peak hourly average (Issue #826)
LOAD_FORECAST_CEILING_LOG_QUIET_MIN = 15  # minutes without a clamp for an hour before its next clamp is a new episode and warns again (Issue #1115)
DEFAULT_MINIMUM_TARGET_SOC = 20  # % minimum SOC for discharge modes
DEFAULT_ALLOW_DW_ENTRY_UNDER_TARGET = (
    False  # Allow DW entry under target when solar can reach target
)
DEFAULT_STALE_SOLAR_CONFIDENCE_CEILING = 0.3
# Minutes of spare pre-charge runway below which the runway backstop arms (fast-follow
# to #901). Runway slack = minutes to DW entry MINUS minutes boost charging needs to
# close the SOC gap, so this is "how much more runway may be lost before the target
# becomes physically unreachable". 0 disables the arm entirely (kill switch).
DEFAULT_PRECHARGE_RUNWAY_MARGIN_MIN = 15.0  # minutes
DEFAULT_ABSENT_SOLAR_CONFIDENCE = 0.3
DEFAULT_SPIKE_PRICE_PERCENTILE = 75  # Only export at top 25% of spike prices
DEFAULT_EXPORT_PRICE_MARGIN = (
    0.10  # $/kWh minimum profit margin for export/re-import arbitrage
)
DEFAULT_OPTIMIZATION_MODE = OPTIMIZATION_MODE_SELF_CONSUMPTION

# Load-sized export floor. Battery export may not drain below what the house is
# forecast to need for the rest of the elevated-price period, times this margin.
# The margin is the allowance for the load forecast being low; 0 disables the floor.
EXPORT_FLOOR_LOAD_MARGIN: Final[float] = 1.5
# A slot is "elevated" when its buy price exceeds this multiple of the horizon's
# median buy price: dear enough that running out there costs real money.
EXPORT_FLOOR_ELEVATED_PRICE_FACTOR: Final[float] = 1.5
# The elevated period ends once prices have stayed normal for this long, so a
# single cheap half-hour inside a peak does not end it and a separate later peak
# (which solar or cheap charging can refill for) is not counted.
EXPORT_FLOOR_NORMAL_RUN_MINUTES: Final[int] = 60
# Energy is only held back for a later slot whose buy price is at least this
# fraction of what selling it now would earn. Below that, selling now and buying
# back later wins even if the load forecast is badly wrong (2026-10-12: the floor
# sat at 100% through a $24/kWh feed-in price to protect $3/kWh evening load).
EXPORT_FLOOR_HOLD_PRICE_RATIO: Final[float] = 0.5
# Spike export in the default mode (issue #1120). A slot's sell price must be at
# least this multiple of the horizon's median buy price before it can count as a
# spike rather than the day's ordinary shape. Same value and same reasoning as
# spike_event._SPIKE_OUTLIER_FACTOR: an ordinary evening peak sells under 2.5x
# the median, the 2026-10-12 intervals sold at 50x and 120x, so neither class
# sits near the boundary. Do not lower it to catch "nearly spikes".
SPIKE_EXPORT_OUTLIER_FACTOR: Final[float] = 4.0
# How far ahead the rebuy price looks: the dearest buy price in this window,
# leaving out the rest of the spike being sold into, is what the exported
# energy is judged against. Twelve hours covers the rest of
# the evening and the night, by which time solar or pre-charge has refilled.
SPIKE_EXPORT_REBUY_LOOKAHEAD_HOURS: Final[float] = 12.0
DEFAULT_SWITCHING_PENALTY = 0.02  # $/switch disincentive (flat knob)
DEFAULT_SWITCHING_PENALTY_PER_KWH = (
    0.40  # $/kWh floor: scales the hurdle to slot energy, damps marginal jitter
)
DEFAULT_TARGET_PENALTY = 0.03  # $/%-point demand window urgency (#885: raised 0.015 -> 0.03 so the soft lever can at least exceed typical charge prices)
DEFAULT_MIN_CYCLE_SAVING = (
    0.25  # $/kWh minimum saving over holding to justify cycling the battery
)
DEFAULT_MIN_HOLD_SAVING = (
    0.0  # $/kWh minimum saving to justify HOLD_STRICT; 0 disables (kill switch)
)
DEFAULT_CHARGE_TAPER_START_PCT = (
    90.0  # Issue #905: hardware holds 5 kW flat through 88% SOC
)
DEFAULT_CHARGE_TAPER_MIN_FACTOR = (
    0.2  # Floor fraction at 100% SOC (unvalidated above ~88%)
)

# Threshold min/max/step (for NumberEntity and options validation)
THRESHOLD_RANGES = {
    CONF_CHEAP_PRICE_PERCENTILE: {
        "min": 5,
        "max": 50,
        "step": 1,
        "unit": "%",
        "icon": "mdi:chart-box-outline",
    },
    CONF_MAX_PRECHARGE_PRICE: {
        "min": 0.00,
        "max": 0.50,
        "step": 0.01,
        "unit": "$/kWh",
        "icon": "mdi:tag-arrow-up-outline",
    },
    CONF_BATTERY_TARGET: {
        "min": 50,
        "max": 100,
        "step": 5,
        "unit": "%",
        "icon": "mdi:battery-check",
    },
    CONF_MIN_CYCLE_SAVING: {
        "min": 0.00,
        "max": 1.00,
        "step": 0.05,
        "unit": "$/kWh",
        "icon": "mdi:battery-sync-outline",
    },
    CONF_MIN_HOLD_SAVING: {
        "min": 0.00,
        "max": 1.00,
        "step": 0.05,
        "unit": "$/kWh",
        "icon": "mdi:battery-arrow-up",
    },
    CONF_SWITCHING_PENALTY_PER_KWH: {
        "min": 0.00,
        "max": 1.00,
        "step": 0.05,
        "unit": "$/kWh",
        "icon": "mdi:swap-horizontal-variant",
    },
    CONF_MINIMUM_TARGET_SOC: {
        "min": 5,
        "max": 30,
        "step": 1,
        "unit": "%",
        "icon": "mdi:battery-lock",
    },
    CONF_COOLING_THRESHOLD: {
        "min": 18.0,
        "max": 30.0,
        "step": 0.5,
        "unit": "°C",
        "icon": "mdi:thermometer-high",
    },
    CONF_HEATING_THRESHOLD: {
        "min": 10.0,
        "max": 22.0,
        "step": 0.5,
        "unit": "°C",
        "icon": "mdi:thermometer-low",
    },
    CONF_EXPORT_PRICE_MARGIN: {
        "min": 0.00,
        "max": 0.30,
        "step": 0.01,
        "unit": "$/kWh",
        "icon": "mdi:currency-usd",
    },
    CONF_SWITCHING_PENALTY: {
        "min": 0.00,
        "max": 0.10,
        "step": 0.01,
        "unit": "$/switch",
        "icon": "mdi:swap-vertical-variant",
    },
    CONF_TARGET_PENALTY: {
        "min": 0.000,
        "max": 0.200,
        "step": 0.005,
        "unit": "$/%-point",
        "icon": "mdi:target",
    },
    CONF_STALE_SOLAR_CONFIDENCE_CEILING: {
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "icon": "mdi:weather-sunny-off",
    },
    CONF_PRECHARGE_RUNWAY_MARGIN_MIN: {
        "min": 0.0,
        "max": 60.0,
        "step": 5.0,
        "unit": "min",
        "icon": "mdi:timer-alert-outline",
    },
    CONF_CHARGE_TAPER_START_PCT: {
        "min": 50.0,
        "max": 99.0,
        "step": 1.0,
        "unit": "%",
        "icon": "mdi:battery-heart-variant",
    },
    CONF_CHARGE_TAPER_MIN_FACTOR: {
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "icon": "mdi:battery-architect",
    },
    CONF_LOAD_SHIFT_MARGIN: {
        "min": 0.0,
        "max": 5.0,
        "step": 0.1,
        "unit": "kWh",
        "icon": "mdi:battery-alert-variant-outline",
    },
    CONF_AWAY_RESERVE: {
        "min": AWAY_RESERVE_MIN,
        "max": BACKUP_RESERVE_MAX_VALID,
        "step": 1,
        "unit": "%",
        "icon": "mdi:bag-suitcase",
    },
}

# -----------------------------------------------------------------------------
# Switch Keys (user-facing toggles)
# -----------------------------------------------------------------------------

SWITCH_AUTOMATION_ENABLED = "automation_enabled"
SWITCH_SPIKE_DISCHARGE_ENABLED = "spike_discharge_enabled"
SWITCH_SPIKE_DISCHARGE_CONSERVATIVE = "spike_discharge_conservative"
SWITCH_DRY_RUN = "dry_run"
SWITCH_DEMAND_WINDOW_BLOCK = "demand_window_block"
SWITCH_ALLOW_DW_ENTRY_UNDER_TARGET = "allow_dw_entry_under_target"
SWITCH_STALE_SOLAR_CONSERVATIVE = "stale_solar_conservative"
SWITCH_DEMAND_WINDOW_FROM_AMBER = "demand_window_from_amber"
SWITCH_PLANNER_KNOWS_CURRENT_MODE = "planner_knows_current_mode"

# Consolidated notification switch (Issue #214)
SWITCH_NOTIFICATIONS_ENABLED = "notifications_enabled"

# Options key prefix under which each switch's state is persisted.
SWITCH_STATE_PREFIX = "switch_state_"

SWITCH_DEFAULTS = {
    SWITCH_AUTOMATION_ENABLED: True,
    # Issue #1120: spike export ships OFF; existing installs are turned off once
    # by async_migrate_entry (config entry 1.1 -> 1.2).
    SWITCH_SPIKE_DISCHARGE_ENABLED: False,
    SWITCH_SPIKE_DISCHARGE_CONSERVATIVE: False,
    SWITCH_DRY_RUN: False,
    SWITCH_DEMAND_WINDOW_BLOCK: True,
    SWITCH_ALLOW_DW_ENTRY_UNDER_TARGET: False,
    SWITCH_STALE_SOLAR_CONSERVATIVE: True,
    SWITCH_DEMAND_WINDOW_FROM_AMBER: False,
    # Issue #1158: off until Jack decides on the replay comparison.
    SWITCH_PLANNER_KNOWS_CURRENT_MODE: False,
    SWITCH_NOTIFICATIONS_ENABLED: True,  # Consolidated notification toggle
}

SWITCH_ICONS = {
    SWITCH_AUTOMATION_ENABLED: "mdi:battery-sync",
    SWITCH_SPIKE_DISCHARGE_ENABLED: "mdi:flash-alert",
    SWITCH_SPIKE_DISCHARGE_CONSERVATIVE: "mdi:shield-check",
    SWITCH_DRY_RUN: "mdi:test-tube",
    SWITCH_DEMAND_WINDOW_BLOCK: "mdi:clock-alert-outline",
    SWITCH_ALLOW_DW_ENTRY_UNDER_TARGET: "mdi:transfer-down",
    SWITCH_STALE_SOLAR_CONSERVATIVE: "mdi:weather-sunny-off",
    SWITCH_DEMAND_WINDOW_FROM_AMBER: "mdi:calendar-clock",
    SWITCH_PLANNER_KNOWS_CURRENT_MODE: "mdi:swap-horizontal-circle",
    SWITCH_NOTIFICATIONS_ENABLED: "mdi:bell",
}

SWITCH_NAMES = {
    SWITCH_AUTOMATION_ENABLED: "Automation Enabled",
    SWITCH_SPIKE_DISCHARGE_ENABLED: "Spike Discharge Enabled",
    SWITCH_SPIKE_DISCHARGE_CONSERVATIVE: "Spike Discharge Conservative",
    SWITCH_DRY_RUN: "Dry Run",
    SWITCH_DEMAND_WINDOW_BLOCK: "Demand Window Block",
    SWITCH_ALLOW_DW_ENTRY_UNDER_TARGET: "Allow DW Entry Under Target",
    SWITCH_STALE_SOLAR_CONSERVATIVE: "Stale Solar Conservative",
    SWITCH_DEMAND_WINDOW_FROM_AMBER: "Demand Window From Amber",
    SWITCH_PLANNER_KNOWS_CURRENT_MODE: "Planner Knows Current Mode",
    SWITCH_NOTIFICATIONS_ENABLED: "Notifications Enabled",
}

# -----------------------------------------------------------------------------
# Select Keys (battery mode selection)
# -----------------------------------------------------------------------------

SELECT_BATTERY_MODE = "battery_mode"
SELECT_OPTIMIZATION_MODE = "optimization_mode"

SELECT_OPTIONS = {
    SELECT_BATTERY_MODE: [
        "automatic",
        "self_consumption",
        "grid_charging",
        "boost_charging",
        "spike_discharge",
        "proactive_export",
    ],
    SELECT_OPTIMIZATION_MODE: OPTIMIZATION_MODE_OPTIONS,
}

SELECT_ICONS = {
    SELECT_BATTERY_MODE: "mdi:battery-sync",
    SELECT_OPTIMIZATION_MODE: "mdi:target",
}

SELECT_NAMES = {
    SELECT_BATTERY_MODE: "Battery Mode",
    SELECT_OPTIMIZATION_MODE: "Optimization Mode",
}

# -----------------------------------------------------------------------------
# Button Keys (utility controls - mode control moved to select entity)
# -----------------------------------------------------------------------------

BUTTON_UPDATE_FORECAST = "update_forecast"
BUTTON_RESET_LEARNING = "reset_learning"

BUTTON_ICONS = {
    BUTTON_UPDATE_FORECAST: "mdi:refresh",
    BUTTON_RESET_LEARNING: "mdi:brain-off",
}

BUTTON_NAMES = {
    BUTTON_UPDATE_FORECAST: "Update Forecast",
    BUTTON_RESET_LEARNING: "Reset Decision Telemetry",
}

# -----------------------------------------------------------------------------
# Platforms
# -----------------------------------------------------------------------------

PLATFORMS = ["sensor", "binary_sensor", "number", "switch", "button", "select"]

# -----------------------------------------------------------------------------
# DP Optimizer configuration (Phase 6 #448)
# -----------------------------------------------------------------------------
# Optimizer is always active after Phase 4 — shadow/assist modes removed.
# All optimizer_control_mode and optimizer_enabled config removed.


# -----------------------------------------------------------------------------
# State Machine Timing Constants
# -----------------------------------------------------------------------------

# Minimum interval between health check corrections.
# Prevents command spam when Teslemetry cloud lags in reflecting a legitimate transition.
STATE_MACHINE_MIN_CORRECTION_INTERVAL_MINUTES = 5

# Issue #1208: the grid-charging listener's own guard, separate from the
# health check's cooldown so a fresh reversion is never dropped. A flip inside
# it is re-checked once when it expires, which bounds listener writes.
GRID_CHARGING_LISTENER_MIN_INTERVAL_SECONDS = 60
# A reversion within the reset window of the listener's last correction is a
# bounce: the guard (and so the re-check delay) doubles, capped at the health
# check's correction cooldown. A correction that holds for the whole window
# resets the guard to the minimum.
GRID_CHARGING_LISTENER_MAX_INTERVAL_SECONDS = (
    STATE_MACHINE_MIN_CORRECTION_INTERVAL_MINUTES * 60
)
GRID_CHARGING_LISTENER_BACKOFF_RESET_SECONDS = 600

# Issue #1211: how long grid charging may stay on while LocalShift is not in
# control (automation off, dry run, Tesla override) before one notification.
GRID_CHARGING_UNATTENDED_ALERT_SECONDS = 15 * 60

# Grace period after successful transition before health checks trigger corrections.
# Prevents false positives when Tesla API is still propagating state changes.
STATE_MACHINE_TRANSITION_GRACE_SECONDS = 30

# Issue #1159: no charge START in the price-boundary gap, i.e. the last
# seconds of a 5-minute interval, or while the price sensor's `estimate` is
# true, waiting at most MAX_WAIT seconds past the boundary.
CHARGE_START_GATE_PRE_BOUNDARY_S = 30
CHARGE_START_GATE_MAX_WAIT_S = 60

# Coalesce entity state changes before running expensive reevaluation.
STATE_CHANGE_COALESCE_SECONDS = 15

# Post-acceptance reserve settle-verify (Tesla-override freeze fix).
# After a transition is accepted, Tesla can silently revert a backup-reserve
# write a few seconds later (the write races the still-settling op-mode change).
# Re-read the reserve after this delay and, if it reverted, re-issue the write
# once and poll for it to stick before declaring the transition successful.
VALIDATION_RESERVE_SETTLE_SECONDS = 10

# Upper bound on one blocking Powerwall/Teslemetry service call (#1369).
# Teslemetry uses HA's shared aiohttp session with no timeout of its own
# (tesla-fleet-api 1.4.2 fleet.py), so the old effective bound was aiohttp's
# 300s default per call: about 15 minutes across the three grid-charging
# attempts, all of it under the evaluation lock. Live decision-lag data (260
# transitions, 1 Nov-21 Dec 2026) shows a whole recipe takes 2.2-4.8s, with one
# 26.3s outlier that may be a single call. 60s is about 2.3x that worst tail,
# so a slow but working call is not failed. Trade-off: a command that timed out
# may still land late; the retries are idempotent and validation, the health
# check and the grid-charging listener correct the rest. A timeout counts as a
# failed write.
SERVICE_CALL_TIMEOUT_SECONDS = 60
VALIDATION_RESERVE_RETRY_TIMEOUT_SECONDS = 10

# -----------------------------------------------------------------------------
# Proactive Export Constants
# -----------------------------------------------------------------------------

# Buffer above current SOC for proactive export reserve setting.
# 5% prevents immediate discharge below reserve threshold.
PROACTIVE_EXPORT_SOC_BUFFER_PERCENT = 5.0

# Issue #1081: while PROACTIVE_EXPORT stays selected, re-step the reserve once SOC
# is within this many points of the tracked reserve. The Powerwall parks at the
# reserve (2026-09-15: SOC 26.2-27.0 against a reserve of 27), so an exact
# comparison would never fire.
PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_PERCENT = 1.0

# Issue #1118: the same trigger while the retailer's price-spike flag is on
# (data.price_spike), so ordinary prices keep the tight 1.0 above.
#
# Sized from the 2026-10-12 history, not from a taper threshold: there is none
# to find. The Powerwall set its discharge rate when the reserve was written, at
# about 0.57 kW per point of headroom (2.40 kW at 4.3 points, 2.89 at 5.0, 2.74
# at 4.7), then let it sag rather than re-rating. What made the step late is the
# SOC sensor: it reports every 5 minutes, about 1.5 points apart at that rate
# (82.0, 80.5, 79.0, 77.5 against a reserve of 77). At 1.0 the 2.0 sample missed
# and the step waited for the 0.5 one. 3.0 is two samples of headroom, so the
# step lands on the sample before the reserve is reached.
#
# Flapping: a step writes SOC - 5 and only lowers the reserve, so after one SOC
# has to fall a further (5 - trigger) points before the next, however the spike
# flag toggles. That alone does not cover a reserve the export floor raised
# (#1116): SOC can sit within 3 points of it without having drained, and the
# floor moves both ways. So the 3.0 trigger also requires SOC to be 2 points
# (buffer - trigger) below where it was at the last reserve write; otherwise the
# 1.0 trigger applies. With SOC steady the spike flag therefore adds no write.
PROACTIVE_EXPORT_RESERVE_STEP_TRIGGER_SPIKE_PERCENT = 3.0

# Issue #1097: how far ahead to read Tesla's sell tariff. Covers the planning
# horizon (~24h) with room for the 30-minute refresh.
TESLA_TARIFF_LOOKAHEAD_HOURS = 48

# Issue #1097: export-inversion watchdog. While PROACTIVE_EXPORT is commanded,
# the battery charging at this rate with the grid importing at this rate is
# Tesla grid-charging instead of exporting (2026-10-05: -5.0 kW / +5.56 kW).
EXPORT_INVERSION_POWER_KW = 1.0
# The power sensors report about once a minute; require the reading to persist
# past one report so a single stale sample cannot trip it.
EXPORT_INVERSION_CONFIRM_SECONDS = 90
# How long export stays off the table after the watchdog trips.
EXPORT_INVERSION_HOLDOFF_MINUTES = 60

# Issue #1228: how long automation readiness must stay lost before the state
# machine falls back to SELF_CONSUMPTION. Inside the window the commanded mode
# is held and no decision is made, so a feed that drops for seconds causes no
# battery write. Two fast ticks: one missed refresh cannot trip it.
READINESS_LOSS_CONFIRM_SECONDS = 120
# After a fallback, inputs must stay valid this long before decisions resume, so
# a one-tick blip between two outages does not end the outage.
READINESS_RECOVERY_CONFIRM_SECONDS = 60
# Issue #1406: how long the optimizer may produce no plan before the running mode
# is given up through the same fallback. Two price intervals, so one missed cycle
# or a restart hiccup never stops a charge. A charge inside the demand window
# does not wait.
PLAN_MISSING_LIMIT_MINUTES = 10
# A failing fallback write is retried after 5, 10, 20 minutes, then this often.
READINESS_FALLBACK_RETRY_CAP_MINUTES = 30
# The readiness checks (keys of ``automation_ready_status``) that gate decisions
# after startup. The forecast check is left out on purpose.
READINESS_GATE_INPUTS = ("soc", "prices_available", "operation_mode", "backup_reserve")

# -----------------------------------------------------------------------------
# Negative FIT Avoidance Constants (Issue #719)
# -----------------------------------------------------------------------------

# Conservative buffer factor for overflow estimates (0.8 = use 80% of forecast)
NEGATIVE_FIT_OVERFLOW_BUFFER_FACTOR: Final[float] = 0.8

# Issue #1103: the most forecast net solar the negative-FIT recoverability floor
# will count on arriving. The share actually used is the smaller of this and the
# measured forecast accuracy (``OptimizerConfig.solar_forecast_accuracy``, the
# figure the #816 target-reach checks discount by), so a good or unmeasured
# forecast keeps the long-standing 80% haircut and a poor one is believed less.
NEGATIVE_FIT_RECOVERY_SOLAR_FACTOR: Final[float] = 0.8

# Minimum net benefit ($/kWh) required to allow proactive export inside
# demand window while running negative-FIT avoidance.
NEGATIVE_FIT_DW_EXPORT_MIN_BENEFIT_PER_KWH: Final[float] = 0.02

# Issue #1103: dollars of spill a negative-FIT window must cost, over the whole
# window, before avoidance opens. Deliberately its own figure and not
# ``min_cycle_saving``: that slider is $/kWh for the grid-charge gate and gets
# tuned (including to 0) for reasons that have nothing to do with this.
NEGATIVE_FIT_MIN_SPILL_COST: Final[float] = 0.25

# Once a window is open it stays open until the forecast's own exposure (every
# kWh of window surplus at its non-positive price, ignoring where the battery
# is) falls below this fraction of the threshold. Exposure does not move when
# the battery pre-discharges, so the plan cannot close its own window, and the
# gap between the two levels stops a forecast revision of a few hundredths of a
# cent flipping the plan on consecutive cycles.
NEGATIVE_FIT_SPILL_RELEASE_FRACTION: Final[float] = 0.5

# -----------------------------------------------------------------------------
# Terminal Salvage Value Constants (Issue #811)
# -----------------------------------------------------------------------------

# Fraction of the cheapest observed buy price credited per kWh of residual
# energy at the horizon boundary. Kept below 1.0 so charging purely to harvest
# the credit always loses at least (1 - fraction) of the outlay.
TERMINAL_SALVAGE_DISCOUNT: Final[float] = 0.5

# Absolute ceiling on the per-kWh salvage credit ($/kWh), so pathological
# tariffs cannot turn residual energy into a reserve-seeking incentive.
TERMINAL_SALVAGE_MAX_PER_KWH: Final[float] = 0.05

# -----------------------------------------------------------------------------
# Tesla Override Detection Constants
# -----------------------------------------------------------------------------

# When Tesla activates Storm Watch, Grid Events, or VPP events, they set
# backup_reserve to 80% and operation_mode to self_consumption, ignoring
# external API commands until the event ends.
TESLA_OVERRIDE_RESERVE_PERCENT = 80.0
TESLA_OVERRIDE_TOLERANCE_PERCENT = 1.0

# The reserve≈80 + self_consumption signature is also reachable by LocalShift's
# own daily force-charge clamp (Tesla firmware resets 81-99 -> 80). When Tesla's
# grid-services / storm-watch signals are unavailable, suppress override
# detection if LocalShift itself commanded a matching state within this window.
TESLA_OVERRIDE_SELF_COMMAND_GRACE_MINUTES = 15

# While yielding to an *uncorroborated* override (signature present but grid
# services / storm watch unknown), re-issue the commanded mode on this cadence
# to test whether control has returned. Bounds a false-positive yield instead
# of yielding indefinitely.
TESLA_OVERRIDE_REPROBE_INTERVAL_MINUTES = 30

# After Tesla releases control (signature clears on its own), wait this long
# before resuming health-check corrections so a genuinely-ending event settles.
TESLA_OVERRIDE_RELEASE_COOLDOWN_MINUTES = 30

# Price-block target (#1104, docs/PRICE_BLOCK_TARGET.md). With the demand window taken
# from Amber (switch on) and no flagged slot ahead, the expensive evening is found from
# the price and load forecast instead. A slot is "dear" when it costs at least this much
# more than the cheapest slot before it. Deliberately not min_cycle_saving: that hurdle
# governs speculative arbitrage; this answers "is the evening dear enough to prepare for".
PRICE_BLOCK_MIN_SPREAD: Final[float] = 0.08
# Shortest run of dear slots (minutes) that counts as a block worth a deadline.
PRICE_BLOCK_MIN_DURATION_MIN: Final[int] = 120
# A dear slot is measured against this share of the horizon's cheapest priced time (a
# duration-weighted percentile of buy prices, floored at 0), not against one slot: a
# single defaulted or negative price must not make an ordinary evening a "block".
PRICE_BLOCK_LOW_PERCENTILE: Final[float] = 0.2
# Longest stretch (minutes) of not-dear slots a block rides through.
PRICE_BLOCK_MAX_GAP_MIN: Final[int] = 30
# A later run replaces the one a plan starts inside only if it begins within this many
# minutes of that run's end: tonight's block beats a 30-minute blip at 14:00 (3 h before
# it), but tomorrow's morning (9 h or more after the evening peak ends) does not displace
# the peak the battery is in.
PRICE_BLOCK_NEXT_RUN_WITHIN_MIN: Final[int] = 360
# A clock window that ended less than this long ago makes a run under way at slot 0 the
# tail of that window, which the price block leaves to the window ahead.
PRICE_BLOCK_WINDOW_TAIL_MIN: Final[int] = 120
# A flagged window starting sooner than this after a dear run is the deadline for it: a
# weekday's morning peak does not displace the 15:00 window. A window further off (Sunday
# evening, Monday's flag at 15:00) leaves the earlier block standing.
PRICE_BLOCK_WINDOW_CLEARANCE_MIN: Final[int] = 720
# SOC points held above the block's forecast net load: the load forecast runs low.
PRICE_BLOCK_HEADROOM_PCT: Final[float] = 5.0
