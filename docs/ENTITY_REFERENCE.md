# Entity Reference

Complete reference for all Home Assistant entities provided by the LocalShift integration.

## Overview

The integration creates **75 entities** grouped under a single "LocalShift" device:

| Category | Count | Entity Type |
|----------|-------|-------------|
| Sensors | 34 | `sensor` |
| Binary Sensors | 12 | `binary_sensor` |
| Switches | 10 | `switch` |
| Numbers | 15 | `number` |
| Selects | 2 | `select` |
| Buttons | 2 | `button` |

**Note:** Grid import/export power values are available as computed values in `CoordinatorData` but are not exposed as separate sensor entities. They can be accessed via template sensors if needed.

---

## Away Mode (Holiday Mode)

The holiday-away slice (`docs/holiday-away/plan.md`) makes LocalShift aware the house is
empty. It is driven by one config-flow/options entry, not a LocalShift-owned entity:

| Option | Config key | Default | Notes |
|--------|-----------|---------|-------|
| Away entity | `away_entity` | unset (`""`) | Names any on/off entity (any domain) that is on while the house is empty, e.g. `input_boolean.holiday_mode`. LocalShift has no dependency on the house's own package — it just reads this entity's state. Unset means today's behaviour, exactly. |

While the away entity is on:

- **Forecast** — the historical load profile switches to the house's own away profile (or, until enough away-hour samples exist, the flat overnight floor); see `sensor.localshift_forecast_diagnostics` above. The weather adjustment is skipped while away: it was learned from at-home hours, so it models the occupants' air-con, not an empty house.
- **Unreadable entity** — if the away entity goes missing, unavailable or unknown, LocalShift holds the last known away state. Only an explicit off, or clearing the option, ends away. After an HA restart it starts as home until the entity loads.
- **Learning** — hours the away entity was on are masked out of the 28-day consumption statistics and the 30-day weather correlation, so a trip doesn't drag down the profile for weeks afterward.
- **Reserve** — the backup reserve (and the planner's discharge floor) rise to [`number.localshift_away_reserve`](#7-numberlocalshift_away_reserve) — see that entity's entry for exactly how each mode's reserve is computed.

All of the above release automatically, within one cycle, when the away entity turns off — nothing needs to be reconfigured by hand.

---

## Signals for other automations

Other Home Assistant automations (a flexible-load queue, climate rules, anything that wants to run a load when energy is cheap) may consume LocalShift only through the small, documented set of signals below. They never read price feeds or LocalShift's plan internals. In the other direction, LocalShift reads only a short list of generic household inputs.

`tests/test_signal_contract.py` keeps this section honest: it fails if an entity listed under "Available now" is removed or renamed, or if an attribute documented for one stops being published.

### Published, stable signals

**Stability promise.** For every signal listed under "Available now", the entity id, the meaning of the state values and the attributes documented here are stable. Attributes are only ever added. An entity id, a state value or an attribute is never renamed or removed without a deprecation note in this section first, stating what replaces it and when it goes. Anything not listed here is internal and may change at any time.

**Cadence, for all of them.** The signals are recomputed on each evaluation cycle: at least once a minute, and sooner when a monitored input changes. No evaluation runs during the startup grace period after a restart, so until the first cycle completes they read their defaults (`HOLD` and `off`).

**Unavailable and unknown.** LocalShift does not mark these entities unavailable when its own inputs are missing; it publishes `HOLD` (or `off`) instead. Home Assistant shows `unavailable` or `unknown` only while the integration is not loaded (for example during a restart or if it is disabled). A consumer should treat `unavailable` and `unknown` exactly like `HOLD`: do nothing that depends on the signal.

#### Available now

##### `sensor.localshift_load_shift_signal`

**Meaning:** Whether the house can add or should shed discretionary load right now without causing grid charging before the demand window.

**State:** one of `INCREASE_LOAD`, `MAINTAIN_LOAD`, `REDUCE_LOAD`, `HOLD`. The value set is part of the contract; new values will not be added without a deprecation note.

| State | Meaning |
|-------|---------|
| `INCREASE_LOAD` | Excess solar is available and there is headroom to add load (`safe_additional_load_kw` above 0.5 and no `grid_charge_risk`). |
| `MAINTAIN_LOAD` | Current balance is fine; no change wanted. |
| `REDUCE_LOAD` | The current load alone is forecast to need grid charging before the demand window (`grid_charge_risk` is true). |
| `HOLD` | No usable signal: the demand window is active, manual override is on, no solar forecast is available for today, or LocalShift has not completed its first evaluation. Make no load decision from it. |

| Attribute | Units / values | Meaning |
|-----------|----------------|---------|
| `recommended_additional_kw` | kW, rounded to 0.1 | Suggested change in load: positive on `INCREASE_LOAD`, `-1.0` on `REDUCE_LOAD`, `0.0` otherwise. |
| `recommended_duration_minutes` | minutes | How long the recommendation is expected to hold; `0` when there is no recommendation. |
| `window_spare_kwh` | float | Inside the demand window: energy left above the minimum SOC at the window's end, negative when short; null outside the window or when it cannot be computed. |
| `window_battery_empty_at` | ISO 8601 time with offset | The start of the first plan slot in the current demand window at whose end the plan has the battery at its floor (the current slot if it is there now); null if it never gets there. |
| `window_plan_import_kwh` | kWh, rounded to 0.01 | The plan's grid import from now to the end of the current window, current slot counted whole; `0.0` when none. |
| `reduce_latched_until` | string | When a latched `REDUCE_LOAD` ends (ISO time), else null. It is read back after a restart so the reduction is not cut short. |
| `signal_reason` | text | Human-readable explanation. For display only; the wording may change, so do not parse it. |
| `signal_confidence` | `low`, `medium` or `high` | How much to trust the signal. |
| `current_excess_rate_kw` | kW, rounded to 0.01 | Solar power currently surplus to the house load. |
| `grid_charge_risk` | `true` / `false` | The current load, with nothing added, is forecast to need grid charging before the demand window. Derived from the forecast, never from battery state of charge alone. |
| `safe_additional_load_kw` | kW, `0.0` to `5.0` | The largest extra continuous load tested (steps of 0.5 kW up to 4.0, then 5.0) that would not cause grid charging before the demand window. It assumes the load runs from now until the demand window starts, so it can read `0.0` for long stretches overnight. `5.0` means "5 kW or more". |

**Reading the two `window_` plan attributes.** `window_battery_empty_at` null with a number in `window_plan_import_kwh` means the battery lasts the window. A time alone does not mean a shortfall: a plan that exports down to the floor late in the window also gives a time, with `0.0` import, so if you care about running short, check the import too. "At its floor" means within 0.5 points. Both null means don't know (outside the demand window, including when the demand-window block switch is off, manual override, no plan this cycle, stale Powerwall inputs, or no plan slot for the window). Stale inputs are only detected after about 30 minutes without a report. If the pricing provider's window flags have a gap, the current window ends at the gap. The plan is rebuilt about every minute, so the time can move, appear or go. The plan's floor is the minimum SOC (or the away reserve); it does not include a storm hold imposed by Tesla.

##### `binary_sensor.localshift_excess_solar_available`

**Meaning:** A simple on/off trigger: there is surplus solar, the battery is full or charging, and adding load is safe.

**State:** `on` only when all of these hold: solar output exceeds house load by more than 0.5 kW; the battery is above 80% or charging; more than 0.5 kWh of excess solar is forecast over the next two hours; `safe_additional_load_kw` is above 0.5; there is no `grid_charge_risk`; the demand window is not active; manual override is off. Otherwise `off`. There is no separate "unknown" state from LocalShift itself.

| Attribute | Units / values | Meaning |
|-----------|----------------|---------|
| `current_excess_kw` | kW, rounded to 0.01 | Solar power currently surplus to the house load. |
| `battery_soc` | percent, rounded to 0.1 | Battery state of charge. |
| `battery_charging` | `true` / `false` | The battery is charging. |
| `can_add_load_now` | `true` / `false` | The forecast and safety part of the conditions above (two-hour excess, headroom, no grid-charge risk, demand window not active, no manual override), without the live solar and battery checks. |
| `safe_additional_load_kw` | kW, `0.0` to `5.0` | Same figure as on `sensor.localshift_load_shift_signal`. |

##### `binary_sensor.localshift_demand_window`

**Meaning:** Whether LocalShift currently treats the demand window as active. Other automations should avoid starting discretionary load while it is `on`.

**State:** `on` when the `switch.localshift_demand_window_block` switch is on and the current time is inside the demand window; `off` otherwise. The window comes from the configured start and end times, or from the pricing provider's own flag when `switch.localshift_demand_window_from_amber` is on. Because of the block switch, `off` does not guarantee a demand window is not running; it means LocalShift is not blocking for one. No attributes.

**Before the first plan (#1244):** after a restart the sensor is `unavailable` until LocalShift has computed its first plan, rather than showing a clock-only value that could flip once the block switch and the provider's window flag are applied. Treat `unavailable` as "not known yet"; `is_state(..., 'on')` conditions read it as not-on.

##### `sensor.localshift_bookings`

**Meaning:** The deferrable loads (washer, dryer, dishwasher) the house has booked with LocalShift, each with the start time LocalShift picked. The house reads `start_at` and starts the appliance then; it never chooses times itself. If LocalShift is unavailable or this sensor is stale, the house starts the load by `latest_finish - duration` regardless.

**State:** the number of bookings that are `booked` or `started`. Bookings are kept across restarts and dropped once their `finish_by` has passed.

| Attribute | Units / values | Meaning |
|-----------|----------------|---------|
| `bookings` | list | One entry per booking: `id`, `name`, `duration_min`, `start_at` (ISO time to start), `finish_by` (the booking's latest finish), `est_kwh`, `status` (`booked`, `started`, `done` or `cancelled`) and `reason` (text, for display only). |

**Start pick:** a booked load counts in the plan as extra consumption (`est_kwh` plus a 20% margin, spread evenly over the run). LocalShift solves one plan for each start on a 15-minute grid between `earliest_start` and `latest_finish - duration` (off the event loop) and takes the cheapest. When a demand window is in the plan, a start that adds grid import before or during it, against the plan without the load, is rejected. If none qualifies, or there is no plan yet, it keeps the earlier pick (first start covered by surplus solar, else `latest_finish - duration`) and `reason` says why. Bookings are placed one at a time and each sees the earlier ones as fixed load.

##### Services `localshift.book_load` and `localshift.cancel_load`

`localshift.book_load` takes `name`, `duration_min`, `est_kwh` or `est_kw`, `earliest_start` and `latest_finish`, and returns the booking (including its `id` and picked `start_at`) as a service response. Called with `booking_id` and `status` (`started` or `done`) instead, it records that the house started or finished the load. A booking only moves forward: `booked`, `started`, `done`.

`localshift.cancel_load` takes a `booking_id`, or a `name` to cancel every active booking with that name, and returns how many it cancelled.

#### Planned (not available yet)

These are decided or proposed but do not exist. Do not build on them until they move to "Available now".

| Signal | Status |
|--------|--------|
| Smarter start times for `localshift.book_load` | [#1238](https://github.com/jackmcintyre/localshift/issues/1238) shipped (plan-chosen starts, staggering, demand-window rule). Planned: [#1239](https://github.com/jackmcintyre/localshift/issues/1239) (re-plan unstarted bookings, lock started ones). |

Not planned: a duration-aware headroom figure ([#1235](https://github.com/jackmcintyre/localshift/issues/1235)) and a per-slot marginal-cost sensor ([#1236](https://github.com/jackmcintyre/localshift/issues/1236)) were both closed as superseded by the booking direction above, so they are not part of the contract.

#### Not part of the contract

The plan and forecast sensors, `optimizer_plan*` (for example `sensor.localshift_optimizer_plan`) and `forecast_*` (for example `sensor.localshift_forecast_prices`), are explicitly not part of the contract. They are LocalShift's working state: their shape, attributes and cadence change with the planner, and no stability promise applies. Every other entity not listed under "Available now" is likewise outside the contract.

### Consumed from the house

LocalShift reads exactly two things from the wider house. Both are optional and set in the integration's options.

| Input | Option key | What LocalShift expects | What it does with it |
|-------|-----------|-------------------------|----------------------|
| Away flag | `away_entity` | Any on/off entity (any domain) that is `on` while the house is empty. Unset by default. | Switches the load forecast to the house's away profile and raises the backup reserve while it is on. See [Away Mode](#away-mode-holiday-mode). An unreadable entity holds the last known state. |
| Weather | `weather_entity` | A Home Assistant `weather` entity. Unset by default. | Its current condition and temperature, plus its forecast from the `weather.get_forecasts` service, feed the temperature-based load prediction. Skipped while the away flag is on. Unset or unavailable means no weather adjustment. |

Nothing else is read from the house. Everything else LocalShift reads is energy-side: the battery and inverter, grid and solar power, electricity prices and the solar forecast.

---

## Entity Categories

Issue #787: every entity's Home Assistant `entity_category`, kept in sync with
the integration's code by `tests/test_entity_category.py`. That test fails
when this table and the code disagree: an entity added, removed, recategorised
or moved to another platform on one side only. Regenerate this table with
`uv run python scripts/dump_entity_categories.py` after any entity change.

The test checks that the table matches the code, not that a category is the
right one. Changing a category in code and regenerating the table passes, so a
green suite does not mean anyone reviewed the choice. The review happens on the
diff to this table in the pull request.

`config` entities appear under the device's Configuration section (and are
excluded from auto-generated dashboards and default Assist exposure);
`diagnostic` entities appear under Diagnostics; `—` entities are primary,
user-facing entities with no category and appear on the main device card.

| Entity ID | Unique ID | Platform | Category |
|-----------|-----------|----------|----------|
| `binary_sensor.localshift_amber_demand_window` | `localshift_amber_demand_window` | `binary_sensor` | — |
| `binary_sensor.localshift_battery_not_following` | `localshift_battery_not_following` | `binary_sensor` | — |
| `binary_sensor.localshift_charge_boost` | `localshift_charge_boost` | `binary_sensor` | — |
| `binary_sensor.localshift_charge_boost_needed` | `localshift_charge_boost_needed` | `binary_sensor` | — |
| `binary_sensor.localshift_charge_forced` | `localshift_charge_forced` | `binary_sensor` | — |
| `binary_sensor.localshift_demand_window` | `localshift_demand_window` | `binary_sensor` | — |
| `binary_sensor.localshift_discharge_forced` | `localshift_discharge_forced` | `binary_sensor` | — |
| `binary_sensor.localshift_excess_solar_available` | `localshift_excess_solar_available` | `binary_sensor` | — |
| `binary_sensor.localshift_price_expensive_coming` | `localshift_price_expensive_coming` | `binary_sensor` | — |
| `binary_sensor.localshift_price_spike_coming` | `localshift_price_spike_coming` | `binary_sensor` | — |
| `binary_sensor.localshift_solar_can_reach_target` | `localshift_solar_can_reach_target` | `binary_sensor` | — |
| `binary_sensor.localshift_tesla_override_active` | `localshift_tesla_override_active` | `binary_sensor` | diagnostic |
| `button.localshift_reset_decision_telemetry` | `localshift_reset_learning` | `button` | config |
| `button.localshift_update_forecast` | `localshift_update_forecast` | `button` | — |
| `number.localshift_away_reserve` | `localshift_away_reserve` | `number` | config |
| `number.localshift_battery_target` | `localshift_battery_target` | `number` | config |
| `number.localshift_charge_taper_min_factor` | `localshift_charge_taper_min_factor` | `number` | config |
| `number.localshift_charge_taper_start` | `localshift_charge_taper_start_pct` | `number` | config |
| `number.localshift_cheap_price_percentile` | `localshift_cheap_price_percentile` | `number` | config |
| `number.localshift_max_pre_charge_price` | `localshift_max_pre_charge_price` | `number` | config |
| `number.localshift_load_shift_window_margin` | `localshift_load_shift_margin_kwh` | `number` | config |
| `number.localshift_min_cycle_saving` | `localshift_min_cycle_saving` | `number` | config |
| `number.localshift_min_hold_saving` | `localshift_min_hold_saving` | `number` | config |
| `number.localshift_minimum_target_soc` | `localshift_minimum_target_soc` | `number` | config |
| `number.localshift_pre_charge_runway_margin` | `localshift_precharge_runway_margin_min` | `number` | config |
| `number.localshift_stale_solar_confidence_ceiling` | `localshift_stale_solar_confidence_ceiling` | `number` | config |
| `number.localshift_switching_penalty` | `localshift_switching_penalty` | `number` | config |
| `number.localshift_switching_penalty_per_kwh` | `localshift_switching_penalty_per_kwh` | `number` | config |
| `number.localshift_target_shortfall_penalty` | `localshift_target_penalty` | `number` | config |
| `select.localshift_battery_mode` | `localshift_battery_mode` | `select` | — |
| `select.localshift_optimization_mode` | `localshift_optimization_mode` | `select` | — |
| `sensor.localshift_automation_ready` | `localshift_automation_ready` | `sensor` | diagnostic |
| `sensor.localshift_bookings` | `localshift_bookings` | `sensor` | — |
| `sensor.localshift_build` | `localshift_build` | `sensor` | diagnostic |
| `sensor.localshift_cloud_event` | `localshift_cloud_event` | `sensor` | — |
| `sensor.localshift_comparison_result` | `localshift_comparison_result` | `sensor` | — |
| `sensor.localshift_cost_electricity_net` | `localshift_cost_electricity_net` | `sensor` | — |
| `sensor.localshift_decision_lag` | `localshift_decision_lag` | `sensor` | diagnostic |
| `sensor.localshift_decision_log` | `localshift_decision_log` | `sensor` | diagnostic |
| `sensor.localshift_demand_peak` | `localshift_demand_peak` | `sensor` | — |
| `sensor.localshift_entity_health` | `localshift_entity_health` | `sensor` | diagnostic |
| `sensor.localshift_excess_solar` | `localshift_excess_solar_kwh` | `sensor` | — |
| `sensor.localshift_forecast_accuracy` | `localshift_forecast_accuracy` | `sensor` | diagnostic |
| `sensor.localshift_forecast_accuracy_comparison` | `localshift_forecast_accuracy_comparison` | `sensor` | diagnostic |
| `sensor.localshift_forecast_battery` | `localshift_forecast_battery` | `sensor` | — |
| `sensor.localshift_forecast_diagnostics` | `localshift_forecast_diagnostics` | `sensor` | diagnostic |
| `sensor.localshift_forecast_history` | `localshift_forecast_history` | `sensor` | diagnostic |
| `sensor.localshift_forecast_prices` | `localshift_forecast_prices` | `sensor` | — |
| `sensor.localshift_forecast_status` | `localshift_forecast_status` | `sensor` | diagnostic |
| `sensor.localshift_integration_status` | `localshift_integration_status` | `sensor` | diagnostic |
| `sensor.localshift_learning_decision_history` | `localshift_learning_decision_history` | `sensor` | diagnostic |
| `sensor.localshift_load_deviation` | `localshift_load_deviation` | `sensor` | diagnostic |
| `sensor.localshift_load_shift_signal` | `localshift_load_shift_signal` | `sensor` | — |
| `sensor.localshift_optimizer_plan` | `localshift_optimizer_plan` | `sensor` | — |
| `sensor.localshift_optimizer_plan_detailed` | `localshift_optimizer_plan_detailed` | `sensor` | diagnostic |
| `sensor.localshift_optimizer_plan_grid` | `localshift_optimizer_plan_grid` | `sensor` | — |
| `sensor.localshift_optimizer_summary` | `localshift_optimizer_summary` | `sensor` | — |
| `sensor.localshift_price_cheap_charge_stop` | `localshift_price_cheap_charge_stop` | `sensor` | — |
| `sensor.localshift_price_cheap_effective` | `localshift_price_cheap_effective` | `sensor` | — |
| `sensor.localshift_price_delta` | `localshift_price_delta` | `sensor` | — |
| `sensor.localshift_solar_forecast_accuracy` | `localshift_solar_forecast_accuracy` | `sensor` | diagnostic |
| `sensor.localshift_solar_weighted_avg_fit` | `localshift_solar_weighted_avg_fit` | `sensor` | — |
| `sensor.localshift_solcast_confidence_today` | `localshift_solcast_confidence_today` | `sensor` | diagnostic |
| `sensor.localshift_solcast_confidence_tomorrow` | `localshift_solcast_confidence_tomorrow` | `sensor` | diagnostic |
| `sensor.localshift_target_soc_minimum` | `localshift_target_soc_minimum` | `sensor` | — |
| `switch.localshift_allow_dw_entry_under_target` | `localshift_allow_dw_entry_under_target` | `switch` | config |
| `switch.localshift_automation_enabled` | `localshift_automation_enabled` | `switch` | — |
| `switch.localshift_demand_window_block` | `localshift_demand_window_block` | `switch` | — |
| `switch.localshift_demand_window_from_amber` | `localshift_demand_window_from_amber` | `switch` | config |
| `switch.localshift_dry_run` | `localshift_dry_run` | `switch` | config |
| `switch.localshift_notifications_enabled` | `localshift_notifications_enabled` | `switch` | config |
| `switch.localshift_planner_knows_current_mode` | `localshift_planner_knows_current_mode` | `switch` | config |
| `switch.localshift_spike_discharge_conservative` | `localshift_spike_discharge_conservative` | `switch` | config |
| `switch.localshift_spike_discharge_enabled` | `localshift_spike_discharge_enabled` | `switch` | config |
| `switch.localshift_stale_solar_conservative` | `localshift_stale_solar_conservative` | `switch` | config |

---

## Sensors

### 1. sensor.localshift_price_cheap_effective

**Purpose:** Dynamic cheap price threshold that adjusts based on urgency.

The effective cheap price is calculated from the base cheap price percentile, then elevated based on how close the demand window is and whether solar can reach the target.

**State:** Current effective cheap price threshold in $/kWh

**Example Data:**
```
State: 0.09
```

**Attributes:**

| Attribute | Type | Description | Example |
|-----------|------|-------------|---------|
| `state_class` | string | Always `measurement` | `measurement` |
| `unit_of_measurement` | string | Always `$/kWh` | `$/kWh` |

---

### 2. sensor.localshift_price_cheap_charge_stop

**Purpose:** Upper boundary of the deadband zone.

**State:** Price threshold in $/kWh where charging should stop

**Example Data:**
```
State: 0.12
```

**Calculation:** `effective_cheap_price + cheap_price_deadband`

This creates a hysteresis zone:
- Charge when price ≤ effective_cheap_price
- Hold when effective_cheap_price < price < stop_price
- Self-consumption when price ≥ stop_price

---

### 3. sensor.localshift_solar_weighted_avg_fit

**Purpose:** Solar-production-weighted average feed-in tariff for remaining daylight hours.

**State:** Weighted average FIT in $/kWh

**Example Data:**
```
State: -0.0053
```

**Attributes:**

| Attribute | Type | Description | Example |
|-----------|------|-------------|---------|
| `total_solar_remaining_kwh` | float | Estimated solar production remaining today (kWh) | `3.5` |

---

### 4. sensor.localshift_forecast_battery

**Purpose:** Predicted battery SOC at demand window start.

**State Class:** `measurement` — Supports long-term statistics (Issue #266)

**State:** Predicted SOC percentage at the demand window start time

**Example Data:**
```
State: 88.8
Attributes:
  predicted_soc: 88.8
  solar_before_dw_kwh: 3.5
  consumption_estimate_kwh: 12.22
  net_solar_kwh: -8.72
  deficit_kwh: 8.24
  can_reach_target: false
  boost_needed: true
  hours_to_target_time: 5.8
  target_reached_today: false
```

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `predicted_soc` | float | Predicted SOC at demand window |
| `solar_before_dw_kwh` | float | Solar energy expected before DW |
| `consumption_estimate_kwh` | float | Estimated consumption before DW |
| `net_solar_kwh` | float | Net energy (solar - consumption) |
| `deficit_kwh` | float | kWh gap to reach target |
| `can_reach_target` | bool | Whether solar alone can fill battery |
| `boost_needed` | bool | Whether 5kW boost is needed |
| `hours_to_target_time` | float | Hours until demand window |
| `target_reached_today` | bool | Whether target was reached today |

---

### 5. sensor.localshift_cost_electricity_net

**Purpose:** Net cost for the day (import cost - export revenue).

**State:** Net cost in $ (negative means profit)

**Example Data:**
```
State: 0.76
Attributes:
  grid_import_cost: 0.76
  grid_export_revenue: 0.0
  battery_savings: 0.37
  battery_charge_cost: 0.02
```

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `grid_import_cost` | float | Total cost of grid imports today ($) |
| `grid_export_revenue` | float | Total revenue from exports today ($) |
| `battery_savings` | float | Value of solar self-consumed ($) |
| `battery_charge_cost` | float | Cost to charge battery from grid ($) |

---

### 6. sensor.localshift_decision_log

**Purpose:** History of mode changes with human-readable reasons.

**State:** Most recent decision reason

**Example Data:**
```
State: Mode changed: Boost Charging -> Grid Charging
Attributes:
  reason: Mode changed: Boost Charging -> Grid Charging
  soc: 34
  buy_price: 0.09
  sell_price: 0.02
  timestamp: 2026-02-26T09:05:37.417348+11:00
  history: [...last 10 decisions...]
```

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `reason` | string | Reason for most recent decision |
| `soc` | float | Battery SOC at time of decision |
| `buy_price` | float | Buy price at time of decision |
| `sell_price` | float | Feed-in price at time of decision |
| `timestamp` | datetime | When decision was made |
| `history` | list | Last 10 decisions |

---

### 7. sensor.localshift_forecast_history

**Purpose:** Historical forecast predictions for comparison with actuals.

**State:** Count of stored predictions

**Example Data:**
```
State: 200
```

**Attributes:**

| Attribute | Type | Description |
|-----------|------|-------------|
| `history` | list | Array of historical forecast snapshots |

---

### 8. sensor.localshift_optimizer_plan

**Purpose:** Core 24-hour optimizer plan with SOC, solar, and consumption data.

**Note:** Phase 5 (#447) renamed from `sensor.localshift_forecast_daily`. Now reads from DP optimizer decisions.

**State:** Count of forecast slots (96 × 15-min slots)

**Example Data:**
```
State: 96
Attributes:
  slot_count: 96
  solcast_today_entries: 48
  solcast_tomorrow_entries: 48
  forecast_slots: [...96 slots...]
  soc_series: [...96 entries...]
  forecast_hourly: [...24 entries...]
```

**Plan Slot Structure:**

Each slot in the optimizer plan contains:

| Field | Type | Description | Example |
|-------|------|-------------|---------|
| `slot_idx` | int | Slot index (0-95) | `0` |
| `action` | string | Optimizer action | `hold`, `charge_grid_normal`, `export_proactive` |
| `reason_code` | string | Why this action was chosen | `IDLE`, `PRICE_ABOVE_THRESHOLD` |
| `objective_terms` | dict | Cost/revenue breakdown | `{import_cost: 0.0, export_revenue: 0.0, ...}` |
| `predicted_soc_pct` | float | Predicted battery SOC (%) | `75.5` |
| `grid_import_kwh` | float | Grid import (kWh) | `0.825` |
| `grid_export_kwh` | float | Grid export (kWh) | `0.0` |

---

### 9. sensor.localshift_forecast_prices

**Purpose:** Price forecast data for history collection.

Split from `forecast_daily` to stay under 16KB limit (Issue #37).

**State Class:** `measurement` — Supports long-term statistics (Issue #266)

**State:** Current effective cheap price ($/kWh)

**Example Data:**
```
State: 0.09
Attributes:
  effective_cheap_price: 0.09
  cheap_charge_stop_price: 0.12
  buy_prices: [...96 slots...]
  sell_prices: [...96 slots...]
```

`buy_prices` and `sell_prices` are not recorded to history (`_unrecorded_attributes`).

---

### 10. sensor.localshift_optimizer_plan_grid

**Purpose:** Grid interaction plan data projected by the DP optimizer.

**Note:** Phase 5 (#447) renamed from `sensor.localshift_forecast_grid`. Now reads projected import/export from optimizer.

**State Class:** `measurement` — Supports long-term statistics (Issue #266)

**State:** Total projected grid import (kWh)

**Example Data:**
```
State: 22.245
Attributes:
  projected_import_kwh: 12.5
  projected_export_kwh: 8.3
  projected_net_cost: 2.45
  action_breakdown:
    HOLD: 70
    CHARGE_GRID_NORMAL: 10
    EXPORT_PROACTIVE: 8
    CHARGE_FOR_DEMAND_WINDOW: 8
  planner: "DP_OPTIMIZER"
```

---

### 11. sensor.localshift_forecast_diagnostics

**Purpose:** Diagnostic and debug data for the forecast system.

Split from `forecast_daily` to stay under 16KB limit (Issue #37).

**State:** Consumption data source (e.g., "statistics", "profile_hour")

**Example Data:**
```
State: statistics
Attributes:
  consumption_source: statistics
  consumption_profile_hours: 24
  consumption_weighting: 0.67
  current_load_kw: 0.791
  weather_entity_id: weather.home_hourly
  weather_temperature_current: 21.6
  weather_condition: rainy
  weather_correlation_confidence: medium
  weather_learning_enabled: true
  weather_avg_cooling_slope: 0.3022
  weather_avg_heating_slope: 0.1845
  weather_avg_r_squared: 0.42
  weather_sample_count: 5723
  away_active: false
  away_profile_source: at_home
  away_masked_hours: 0
  weather_away_masked_hours: 0
  away_floor_kw: null
```

`away_active`, `away_profile_source` (`at_home` / `away_floor` / `away_profile`),
`away_masked_hours` and `away_floor_kw` cover the empty-house forecast
(docs/holiday-away/plan.md "What to build" item 2): while away, the historical
profile is replaced by the away profile once there are enough full-away-hour
samples, or by the flat overnight floor until then.
`weather_away_masked_hours` is the away-hour count masked out of the separate
weather-correlation learning window (item 3).

`load_forecast_profile_rungs` (Issue #1006) names, for each hour in the latest
load forecast, which historical profile fed it — e.g.
`{"Fri 23:00": "day_4", "Sat 00:00": "aggregate_weekend"}`. `day_N` is that
day-of-week's own profile (Mon=0), `aggregate_weekday` / `aggregate_weekend`
the pooled fallback, `global_avg` the all-days average, and
`away_profile` / `away_floor` the empty-house forecast. An hour drops a rung
when its bucket has too few samples in the 28-day window (3 for a day bucket,
6 for an aggregate); the log line `Load profile rungs` records each change.

---

### 12. sensor.localshift_target_soc_minimum

**Purpose:** Minimum target SOC for discharge modes (base reserve).

**State:** Configured minimum SOC percentage

**Example Data:**
```
State: 10.0
```

**Configuration:** Set via `number.localshift_minimum_target_soc`

This is the floor SOC maintained during spike discharge and proactive export modes to protect battery health and ensure reserve capacity.

---

### 13. sensor.localshift_excess_solar

**Purpose:** Forecasted excess solar energy available for discretionary loads.

**Note:** Entity ID is `sensor.localshift_excess_solar`.

**State:** Total excess solar until battery reaches 100% (kWh)

**Example Data:**
```
State: 0.0
Attributes:
  excess_current_hour_kwh: 2.07
  excess_next_2h_kwh: 3.85
  excess_next_4h_kwh: 4.6
  excess_until_battery_full_kwh: 0.0
  can_add_load_now: false
  safe_additional_load_kw: 0.0
  forecast_confidence: high
  current_excess_rate_kw: 0.26
  negative_fit_window_start: 2026-02-26T09:30:00+11:00
  negative_fit_window_duration_minutes: 320
```

**Use Case:** Automate discretionary loads (AC, pool pump, EV) to consume excess solar that would otherwise export at negative or low FIT prices.

---

### 14. sensor.localshift_load_shift_signal

**Purpose:** Simple actionable signal for load-shifting automations.

**State:** One of the following signals:

| Signal | Meaning | Action |
|--------|---------|--------|
| `INCREASE_LOAD` | Excess solar available | Turn on discretionary loads |
| `MAINTAIN_LOAD` | Current balance is good | No changes needed |
| `REDUCE_LOAD` | Risk of grid charging | Turn off discretionary loads |
| `HOLD` | No signal / initializing | Wait for data |

**Example Data:**
```
State: REDUCE_LOAD
Attributes:
  recommended_additional_kw: -1.0
  recommended_duration_minutes: 60
  signal_reason: Current load may trigger grid charging
  signal_confidence: high
  current_excess_rate_kw: 0.26
  grid_charge_risk: true
  safe_additional_load_kw: 0.0
```

`grid_charge_risk` is true when the current load, with nothing added, is forecast to need grid charging before the demand window. `REDUCE_LOAD` is emitted only in that case; it is forecast-derived and never comes from battery SOC alone. Finite headroom (for example 4 kW safe, 5 kW not) is not risk and reads `INCREASE_LOAD` with `safe_additional_load_kw: 4.0`.

**Icon:** Dynamic based on signal (arrow-up-bold, arrow-down-bold, check-circle, pause-circle)

---

### 15. sensor.localshift_forecast_accuracy

**Purpose:** Compares past forecast predictions with actual outcomes to track accuracy.

Added in Issue #37 Phase 2 to monitor how well the forecast system predicts SOC and prices.

**State Class:** `measurement` — Supports long-term statistics (Issue #266)

**State:** SOC accuracy percentage for 1-hour predictions

**Example Data:**
```
State: 92.9
Attributes:
  soc_error_15min: 4.3
  soc_error_1h: 7.1
  soc_error_4h: 0.0
  soc_accuracy_15min: 95.7
  soc_accuracy_1h: 92.9
  soc_accuracy_4h: 100.0
  buy_price_error_1h: -0.03
  sell_price_error_1h: -0.02
  comparisons_made: 604
  last_comparison_time: 2026-02-26T09:08:34+11:00
  first_prediction_time: 2026-02-22T17:50:14+11:00
  history_count: 203
```

---

### 16. sensor.localshift_integration_status

**Purpose:** Overall integration health status.

Added in Issue #94 to provide a simple status indicator for dashboards.

**State:** One of the following status strings:

| Status | Meaning |
|--------|---------|
| `ok` | All required entities are available |
| `degraded` | A non-required input needs attention (see `warnings`) |
| `error` | Required entities are missing, unavailable, `unknown` or hold an invalid value |

**Example Data:**
```
State: ok
Attributes:
  message: All systems operational
  error_count: 0
  warning_count: 0
  required_entities_healthy: true
  errors: []
  warnings: []
  last_check: 2026-02-26T09:08:34+11:00
  synthetic_slot_rate: 0.0
  synthetic_slot_degraded: false
  synthetic_slot_health: {rate: 0.0, degraded: false, sample_count: 12, consecutive_above: 0, consecutive_below: 12, last_sample_at: 2026-02-26T09:08:10+11:00}
```

**Weather feed (Issue #1408):** when a configured weather entity has been
missing, `unavailable` or `unknown` for 6 hours in a row, the status is
`degraded` and `warnings` says that load and solar forecasts may be missing
their weather adjustment (`message` gives only a count when there are several
warnings, and only the errors when there is an error). Any readable value clears
it. The 6 hours start again when the weather entity is changed, Home Assistant
restarts or the integration reloads. A weather entity that has a state but no
temperature or forecast never warns. It never holds automation.

**Synthetic slot-0 rate (Issue #956):** `engine/slot_schedule.py` prices slot 0
("now") synthetically whenever no entry from the configured
`pricing_general_forecast` source covers the current moment — it borrows the
next interval's price instead and logs a `SYNTHETIC SLOT FALLBACK` warning.
A single synthetic slot is harmless (one missed tick); a sustained run means
the configured forecast source has stopped producing usable data. Each
optimizer evaluation records whether slot 0 was synthetic onto a rolling
~60-minute window (capped at 240 samples):

- `synthetic_slot_rate` — share of the window's evaluations where slot 0 was
  synthetic (0.0–1.0).
- `synthetic_slot_degraded` — `true` once that rate has stayed at or above
  0.5 for 3 consecutive evaluations (with at least 6 samples in the window
  to avoid flagging on a single cold-start sample); it clears automatically
  once the rate drops back below 0.5 for 3 consecutive evaluations. Streaks
  count evaluations, not wall-clock time.
- `synthetic_slot_health` — the tracker's full state (`rate`, `degraded`,
  `sample_count`, `consecutive_above`, `consecutive_below`, `last_sample_at`),
  for diagnostics. Not recorded to history (`_unrecorded_attributes`).
  The window is only aged when a new evaluation is recorded, so if
  evaluations stop the rate, count and `degraded` flag freeze at their last
  values; `last_sample_at` (#996) is the time of the newest sample, and a
  value more than a few minutes old means the rest is stale.

While `synthetic_slot_degraded` is `true`, `state` escalates from `ok` to
`degraded` (never downgrading an existing `error`) and `message` reads
"no price forecast entry covered the current interval in N% of the last
hour's evaluations", naming the configured forecast entity to check. It
describes missing coverage rather than synthetic pricing because the count
also includes evaluations where no slots were built at all (#998). If the configured forecast
source has *never* produced an entry covering "now" since startup, a single
loud `WARNING` fires once, naming that entity, independently of the rolling
rate. This also covers the total-outage case where the configured source
yields *no* usable forecast entries at all (an empty or missing
`general_forecast`): that evaluation is still recorded as a non-covering
sample even though no slot 0 was ever built to be priced synthetic, so a
complete forecast-source outage reaches the same rate, degrade, and startup
checks as a partial one.

**Icon:** Dynamic (check-circle for ok, alert-circle for degraded, close-circle for error)

---

### 17. sensor.localshift_entity_health

**Purpose:** Detailed health status for all tracked entities.

Added in Issue #94 for detailed diagnostics and troubleshooting.

**State:** Count of healthy entities (e.g., `15/16`)

**Example Data:**
```
State: 15/16
Attributes:
  entities: {...per-entity status...}
  errors: []
  warnings: []
```

---



### 18. sensor.localshift_learning_decision_history

**Purpose:** Recent decision history with measured outcomes.

Telemetry only — nothing reads these records back to change behaviour. See
[LEARNING_SYSTEM.md](LEARNING_SYSTEM.md).

**State:** Count of decisions in last 24 hours

**Example Data:**
```
State: 20
Attributes:
  decisions: [...last 20 decisions...]
```

`decisions` is not recorded to history (#1317): twenty records are over the recorder's 16,384-byte limit.

---


### 19. sensor.localshift_decision_lag

**Purpose:** Time between decision timestamp and implementation timestamp.

Added in Issue #501. Tracks the latency between when a decision is made and when it is actually implemented by the Powerwall.

**State Class:** `measurement`

**State:** Decision lag in seconds

**Example Data:**
```
State: 45.2
Attributes:
  current_lag: 45.2
  last_transition:
    timestamp: "2026-02-26T09:05:37"
    lag_seconds: 45.2
    mode_from: "self_consumption"
    mode_to: "grid_charging"
  history: [...last 20 transitions...]
  avg_lag_24h: 38.5
  max_lag_24h: 120.3
  min_lag_24h: 12.1
  total_transitions: 15
  decision_timestamp: "2026-02-26T09:05:00"
  implementation_timestamp: "2026-02-26T09:05:45"
  boundary_lag_seconds: 23.4
  boundary_lag_grant_source: price
  boundary_lag_history: [...last 20 boundary-lag measurements, tagged by grant_source...]
  anticipated_transitions_today: 0
  anticipation_corrections_today: 0
```

Issue #510 slice 1 (measurement only) adds `boundary_lag_seconds` / `boundary_lag_history`: how far into its 5-minute price interval each transition landed, tagged by `grant_source` (`price`, `spike`, `demand_window`, `soc_floor`, `plan_charge`, `price_confirmed`, `charge_start_gate`, `debounce`, `retry`, `backstop`, `unknown`). `debounce` and `retry` (#941) mark a transition that did not land on a fresh price grant — a debounce timer completing, or a retry of a command the controller rejected or the entity validator blocked — and should be excluded from the Amber-latency baseline the same way `backstop` is. `charge_start_gate` (#1159) marks a charge start that was held through the price-boundary gap and committed on the first evaluation after it, so it lands tens of seconds into the interval by design. Each boundary-lag history entry's `from_mode` (#940) is the previously *commanded* mode, not the transition's own target (`data.active_mode`, which always equals the target); the `from_mode` field of the `history` entries above means the same thing (#967), so both rings agree on its meaning. Internally the boundary-lag ring is partitioned per `grant_source` (200 entries each, #942/#990 — enough per-source samples for #510 slice 3's Amber-latency tail estimate) so a backstop correction burst can never evict the price-tagged samples; the attribute is still the last 20 entries overall, flattened from that per-source ring into one chronologically ordered list. `anticipated_transitions_today` / `anticipation_corrections_today` are declared here and daily-reset but stay at 0 until a later slice implements the anticipatory logic they count. No new entity — these are attributes on this existing sensor.

`history` and `boundary_lag_history` are excluded from the recorder (#945): they are on the live state but not in the entity's stored history. The scalar attributes are still recorded, including `boundary_lag_seconds` and `boundary_lag_grant_source` (the `grant_source` of the latest boundary-lag measurement). Recorded together, those two let the per-source lag distribution be rebuilt from recorder history after a restart, which the in-memory ring does not survive.

---

### 20. sensor.localshift_forecast_status

**Purpose:** Current forecast data readiness status.

Added in Issue #319. Indicates whether forecast data is ready for automation decisions.

**State:** One of: `ready`, `partial`, `stale`, `error`

| Status | Meaning |
|--------|---------|
| `ready` | All forecast data available and fresh |
| `partial` | Some forecast data missing or stale |
| `stale` | Forecast data is outdated |
| `error` | Error loading forecast data |

**Example Data:**
```
State: ready
Attributes:
  forecast_ready: true
  solcast_today_entries: 48
  solcast_tomorrow_entries: 48
  debug_mode_source: "normal"
```

**Icon:** Dynamic (check-circle for ready, alert-circle for partial, close-circle for stale, weather-sunny-alert for error)

---

### 21. sensor.localshift_automation_ready

**Purpose:** Overall automation readiness status.

Added in Issue #349. Combines all readiness checks into a single indicator.

An unavailable or unknown backup reserve entity fails the `backup_reserve` check (#1308): decisions are held as for any other missing input, and no charge or discharge mode is inferred from it.

**State:** `ready` or `not_ready`

**Example Data:**
```
State: ready
Attributes:
  automation_ready: true
  status_checks:
    soc_available: true
    prices_available: true
    forecast_ready: true
    mode_valid: true
  missing_inputs: []
  soc: 75.5
  operation_mode: "self_consumption"
  backup_reserve: 10.0
  prices_available: true
  forecast_status: "ready"
```

**Icon:** Dynamic (check-decagram for ready, decagram-outline for not ready)

---

### 22. sensor.localshift_solar_forecast_accuracy

**Purpose:** Solar forecast accuracy compared to actual generation.

Tracks how well the Solcast solar forecast matches actual solar production.

**State Class:** `measurement`

**State:** Solar forecast accuracy percentage (0-100%)

**Example Data:**
```
State: 92.5
Attributes:
  bias: 0.05
  mape: 7.5
  sample_count: 30
```

**Icon:** `mdi:solar-power-variant`

---

### 23. sensor.localshift_load_deviation

**Purpose:** Real-time diagnostic for current load-vs-forecast deviation while an optimizer runtime plan is active.

Added in Issue #678. This sensor tracks the absolute deviation between live household load and the current forecast slot, along with the sustained/spike breach window and re-optimization cooldown state.

**State Class:** `measurement`

**State:** Absolute load deviation in kW for the current optimizer slot

**Example Data:**
```
State: 1.25
Attributes:
  status: triggered
  triggered: true
  breach_type: sustained
  actual_kw: 2.25
  forecast_kw: 1.0
  current_slot_index: 0
  sustained_started_at: 2026-03-12T12:00:00+00:00
  spike_started_at: null
  last_triggered_at: 2026-03-12T12:11:00+00:00
  cooldown_until: 2026-03-12T12:26:00+00:00
  cooldown_remaining_seconds: 900
```

**Status values:**

| Status | Meaning |
|--------|---------|
| `inactive` | Optimizer runtime plan is not currently active |
| `no_current_slot` | No forecast slot matches the current time |
| `no_reading` | The load power sensor is unreadable (#1312); the deviation timers restart |
| `normal` | Deviation is below all trigger thresholds |
| `pending` | A sustained or spike breach window is accumulating |
| `cooldown` | Re-optimization is temporarily blocked after a recent trigger |
| `triggered` | A sustained/spike breach exceeded its duration and re-optimization was requested |

---

### 24. sensor.localshift_cloud_event

**Purpose:** Real-time diagnostic for solar cloud event detection and re-optimization status.

Added in Issue #685. Monitors actual solar production vs forecast for sudden cloud events. Triggers re-optimization when production drops significantly below Solcast forecast (onset: <50% for >10min; severe: <25% immediate) and detects clearing (production >120% of depressed average for >10min).

**State:** Current actual-to-forecast ratio (dimensionless, 0.0-1.0+); 0.0 when inactive or no forecast

**Example Data:**
```
State: 0.2000
Attributes:
  status: triggered
  triggered: true
  event_type: onset_severe
  actual_kw: 1.0
  forecast_kw: 5.0
  ratio: 0.2
  cloud_scale_factor: 0.2
  depressed_avg_kw: null
  onset_started_at: null
  clearing_started_at: null
  last_triggered_at: 2026-03-12T12:00:00+00:00
  cooldown_until: 2026-03-12T12:15:00+00:00
  cooldown_remaining_seconds: 900
```

**Status values:**

| Status | Meaning |
|--------|---------|
| `inactive` | Optimizer runtime plan is not currently active |
| `no_forecast` | Solcast forecast unavailable or below minimum threshold (0.3 kW) |
| `normal` | Solar production within normal range of forecast |
| `cooldown` | Onset re-trigger is temporarily blocked after a recent event |
| `onset_pending` | Moderate onset (<50%) detected but 10-min window accumulating |
| `cloud_event` | Currently in cloud event, tracking samples for clearing detection |
| `clearing_pending` | Clearing detected but 10-min window accumulating |
| `triggered` | Event threshold exceeded and re-optimization was requested |
| `no_reading` | The solar power sensor is unreadable (#1312). An event already running is kept, and the onset and clearing timers restart. The outage is also left out of the solar accuracy record |

**Event types:**

| Event Type | Trigger |
|------------|---------|
| `onset_severe` | Ratio < 25% — triggers immediately |
| `onset_moderate` | Ratio < 50% — triggers after 10-min confirmation |
| `clearing` | Production > 120% of depressed average — triggers after 10-min confirmation |

**Icon:** `mdi:weather-partly-cloudy`

---

### 25. sensor.localshift_optimizer_plan_detailed

**Purpose:** Detailed DP optimizer plan with full decision breakdown.

**Note:** Phase 5 (#447) renamed from `sensor.localshift_optimizer_shadow_plan`. DP optimizer is now the active planner.

**Recorder Note (#467):** The `decisions` attribute is excluded from database recording because it can exceed 26KB (larger than the 16KB recorder limit). The attribute remains available in real-time for dashboard charts, but historical queries will not include it. `computed_at` and `solar_confidence_avg` are not recorded either. Other attributes (`enabled`, `success`, `total_slots`) are recorded normally.

**State:** One of: `computed`, `error`, `disabled`

**Example Data:**
```
State: computed
Attributes:
  enabled: true
  success: true
  error_message: null
  decisions:
    - slot_index: 0
      timestamp_iso: "2026-03-01T10:00:00+11:00"
      action: "hold"
      reason_code: "PRICE_ABOVE_THRESHOLD"
      predicted_soc_pct: 75.5
      grid_import_kwh: 0.0
      grid_export_kwh: 0.0
      is_demand_window: false  # the plan treated this slot as a demand-window slot (#1104)
    - ...
  total_slots: 48
  computed_at: "2026-03-01T10:00:00+11:00"
```

**Icon:** Dynamic (mdi:check-circle for success, mdi:alert-circle for error/disabled)

---

### 26. sensor.localshift_optimizer_summary

**Purpose:** DP optimizer run summary.

**Note:** Phase 5 (#447) renamed from `sensor.localshift_optimizer_shadow_summary`. Shows aggregate metrics from the optimizer run.

**State:** One of: `success`, `failed`, `disabled`

**Example Data:**
```
State: success
Attributes:
  enabled: true
  success: true
  error_message: null
  computed_at: "2026-03-01T10:00:00+11:00"
  config_options:
    battery_target: 80
    cheap_price_percentile: 25
```

**Attributes (existing):**
- `terminal_shortfall_pct` - Projected % shortfall from target at horizon end
- `computed_at` - Timestamp of last optimization run
- `solve_status` - Status of optimizer solve

**Attributes (new):**
- `battery_not_following` - Why the battery is not (`self_draining`), or may not be (`storm_watch`), following the plan. Present only while something is detected. See `binary_sensor.localshift_battery_not_following`. The state stays `success`, which only says the optimizer run finished; the icon changes to mdi:alert-outline while this is set
- `peak_soc_pct` - Maximum SOC projected in the plan
- `dw_entry_soc_pct` - SOC at demand window entry (null if no DW)
- `dw_entry_solar_only_soc_pct` - SOC (%) entering the demand window on solar alone with no grid charging, from the raw forecast (Issue #1273). Null if no DW. `dw_entry_soc_pct` is the plan's own figure (grid charging included, raw solar), so it can read higher than the battery will actually reach
- `dw_entry_solar_only_discounted_soc_pct` - The same solar-only SOC with the solar gain discounted by `forecast_accuracy`. This is the discount the charge decisions (shortfall risk, the #816 sufficiency gate, the required-charge estimate) apply. When solar-only SOC falls over the window, #816 counts no loss below the current SOC while this figure shows the fall: same decision, different number. When it sits below the target while `dw_entry_soc_pct` reaches it, the plan relies on forecast solar the planner does not trust, which is the case for a hedge charge. Null if no DW
- `next_window_tail_start_idx` - Index of the first plan slot that was planned for the demand window opening after the horizon ends (Issue #1033). Always 1 or later, and its slot always starts at least 30 minutes after slot 0 starts: neither slot 0 nor any slot the clock can reach during the compute cycle is the tail's. Null when the tail was not re-planned (`next_window_tail_status` says why); `terminal_shortfall_pct` and `dw_entry_soc_pct` always describe the window before it
- `next_window_tail_status` - Why the plan tail was or was not re-planned for the next demand window (Issue #1033). Set on every successful plan, so a tail that never runs can be told from one with nothing to do. Every value except `applied` means the plan is the main solve's, unchanged:
  - `applied` - the tail from `next_window_tail_start_idx` on was re-planned
  - `gap_too_long` - the next window is far enough past the feed that normal-rate charging in the gap can refill the battery from the floor (about five hours). The usual value outside the afternoon
  - `no_charge_window` - `switch.localshift_demand_window_from_amber` is on and Amber flags no window anywhere in the horizon (off-season, or any day the tariff does not charge), so there is no window for a tail to prepare for; the price block, if one is found, is the only deadline
  - `no_gap` - no gap was measured: the feed ends inside a demand window (the usual value from about 15:30, once tomorrow's entry slot is in the feed), or there were no slots
  - `no_tail_slots` - nothing to re-plan: the window the main solve handled runs to the end of the feed, or a later window is already inside it
  - `whole_plan_skipped` - no demand window in view and the plan does not start inside one, so the tail would be the whole plan including slot 0. Refused, so the tail can never change the executed command. Needs a truncated or stale price feed; if this persists, look at the feed
  - `tail_too_close` - the tail would start less than 30 minutes after slot 0 starts (`NEXT_WINDOW_TAIL_MIN_LEAD_MIN`). Refused: the executor picks the slot to act on by wall clock when it applies the plan, so a tail that close could be the slot it reads if the clock crosses a slot boundary during the cycle. Seen for the last 25 minutes of a demand window (20:35 to 21:00) on a feed that ends short of the next window; clears by itself at 21:00, when the plan no longer starts inside a window
  - `under_target_mode` - `allow_dw_entry_under_target` is on; the tail is not planned in that mode
  - `away_reserve_covers` - the away reserve already holds the battery above what the next window needs. Only reported when the planned SOC at the tail start is at or above the reserve; a battery below it is planned the normal way
  - `disabled` - `OptimizerConfig.next_window_tail_enabled` is False (a code default, not an entity)
  - `main_unsuccessful` / `solve_unsuccessful` - the main solve, or the tail solve, returned no usable plan
  - `failed` - the tail solve raised. The main plan is kept; logged with a traceback at WARNING once a day per distinct failure (`Next-window tail failed`; a different exception type or message is a WARNING again, at most five a day) and at DEBUG for repeats
- `next_window_gap_min` - Minutes from the end of the last plan slot to the next demand-window start, as given to the planner. Null when none was measured (see `no_gap`)
- `next_window_required_soc_pct` - SOC the tail has to hold at the end of the horizon: the target less what normal-rate charging can add before the window opens
- `next_window_entry_soc_pct` - SOC the re-planned tail reaches at the end of the horizon
- `forecast_accuracy` - Current forecast accuracy (0-1). This is the discount that acts on the plan: the pre-charge gate and the required-charge estimate scale projected solar gain by it, with no floor, and the negative-FIT recoverability floor is capped by it. The shortfall classifier also uses it, but only to choose the reported reason code
- `accuracy_discount_factor` - `forecast_accuracy` floored at 0.5 (0.5-1.0). Diagnostic only: not applied to the plan anywhere (Issue #1132). Equal to `forecast_accuracy` unless accuracy is below 0.5
- `slot0_price` - What the current slot was priced on (Issue #1119):
  - `buy`, `sell` - the prices the planner used ($/kWh)
  - `buy_source`, `sell_source` - `forecast_current` (the forecast entry covering now) or, for sell, `forecast_window` (no feed-in entry covers now; 15-minute lookup used)
  - `buy_estimate`, `sell_estimate` - Amber's `estimate` flag for that entry: true until the interval's price is confirmed, null when the source carries none
  - `export_start_deferred` - true when an unconfirmed sell price kept the current slot from starting an export (first 90 s of the interval; an export already running is not interrupted). If a mode decision was taken while this was true, one further decision, able only to start the export, is granted once it clears
  - `live_buy`, `live_sell` - the price sensors' own states, for comparison
- `spike_export` - Whether the current slot counted as a genuine price spike, and what it was judged against (Issue #1120):
  - `enabled` - the state of `switch.localshift_spike_discharge_enabled`. When false the rule is off: `disabled_by` names the switch, `admitted`, `exporting` and `skip_debounce` are all false, and the price fields below are absent because nothing was judged
  - `admitted` - true when the current slot's sell price reached `min_sell`. In `self_consumption` mode this is what lets the planner consider exporting below the same interval's buy price; the planner still decides
  - `exporting` - true when the slot was admitted and the plan's current action is export
  - `sell` - the sell price that was judged ($/kWh)
  - `later_spike_sell` - the dearest sell price in the rest of the same spike: the unbroken run of slots after the current one whose sell price is at or above `spike_floor`. Null when the next slot is already ordinary. The current slot is not admitted while a later one pays more
  - `rebuy_price`, `rebuy_at` - the dearest buy price in the next 12 hours of the plan once that run is over, and the slot it falls in: the worst the exported energy could cost to replace
  - `min_sell` - the sell price needed: the largest of `spike_floor`, `rebuy_price` / round-trip efficiency + `export_price_margin`, and `later_spike_sell`
  - `spike_floor`, `median_buy` - 4x the horizon's median buy price, and that median
  - `skip_debounce` - true when `exporting` is true and Amber has confirmed the sell price (`slot0_price.sell_estimate` false). The export start then skips the 2-minute export debounce. An estimate, or a price with no confirmation flag, never sets it

`config_options`, `cycle_id` and `solve_time_seconds` are not recorded to history (`_unrecorded_attributes`); the rest are.

**Icon:** Dynamic (mdi:check-circle-outline for success, mdi:alert-circle-outline for failed, mdi:minus-circle-outline for disabled)

---

### 27. sensor.localshift_comparison_result (Issue #300)

**Purpose:** Comparison result between primary and shadow pricing sources.

Added in Issue #300 for A/B comparison between Amber and Amber Express pricing data.

**State:** `match` if primary and shadow decisions align, `mismatch` otherwise

**Example Data:**
```
State: match
```

**Icon:** `mdi:compare`

---

### 28. sensor.localshift_price_delta (Issue #300)

**Purpose:** Price difference between primary and shadow pricing sources.

Added in Issue #300 to show the delta between Amber and Amber Express prices.

**State:** Price difference in $/kWh

**Example Data:**
```
State: 0.0200
Attributes:
  unit_of_measurement: $/kWh
```

**Icon:** `mdi:currency-usd`

---

### 29. sensor.localshift_build

**Purpose:** Which commit the running copy of LocalShift was deployed from, so
the running code can be compared with `main`.

The deploy writes `custom_components/localshift/BUILD/build.json` into the
deployed copy (`scripts/write_build_stamp.sh`, run by the HA host's pull deployer); the sensor reads it
once at setup, off the event loop. The file is not in git. A copy deployed
without it, or with a damaged one, reports `unknown`. A new stamp shows after
the integration reloads or Home Assistant restarts. See
`docs/DEVELOPER_GUIDE.md`, "Build stamp".

**State:** Short commit sha (7 characters), or `unknown`.

**Attributes:**

| Attribute | Meaning |
|-----------|---------|
| `commit` | Full commit sha, or `unknown` |
| `build_time` | When the deploy wrote the stamp (UTC, ISO-8601), or null |
| `dirty` | `true` if the checkout had uncommitted changes under `custom_components/localshift`, so the running code is not exactly `commit`; null when unknown |

**Example Data:**
```
State: 0123456
Attributes:
  commit: 0123456789abcdef0123456789abcdef01234567
  build_time: 2026-10-18T01:02:03Z
  dirty: false
```

**Icon:** `mdi:source-commit`

---

### 30. sensor.localshift_demand_peak

**Purpose:** This billing month's highest half-hour of grid import inside the
demand window: the half-hour a demand charge is set by. Read-only: it does not
affect planning, battery commands or the load shift signal.

**State:** average kW of that half-hour (its kWh times two). `unknown` when no
meter is configured, and until a demand-window half-hour of the billing period
has finished (all month, if Amber marks no demand window that month).

**Settings** (options flow, Settings):

| Setting | Default | Meaning |
|---------|---------|---------|
| Grid Import Meter | none | A cumulative grid import energy sensor (Wh, kWh, MWh or another energy unit). It may reset daily. Changing it starts the count again. |
| Demand Rate | none | Cents per kW per day. With no rate no cost is shown. |
| Billing Reset Day | 1 | Day of the month the bill starts again; the month's last day when the month is shorter. |

**Attributes:**

| Attribute | Meaning |
|-----------|---------|
| `half_hour_start` | When the peak half-hour began (:00 or :30, local ISO time) |
| `estimated_cost` | Present only with a rate set: peak kW x rate (cents per kW per day) x days in the billing period / 100, in your currency's main unit. **Neither this formula, the rate nor the reset day has been checked against a bill.** |
| `billing_period_start` | First day of the period the peak belongs to |
| `incomplete_half_hours` | Demand-window half-hours of this period whose energy could not be pinned down (restart, meter unavailable, meter reset or fault). They never set the peak |
| `peak_is_lower_bound` | `true` when any such half-hour exists, or counting began after the period did: a higher half-hour may have been missed |
| `tracking_since` | When counting began. Half-hours before it are not included. Moving the reset day can start it again |
| `meter_delay_seconds` | How far behind the meter is taken to run |
| `meter_entity` | The configured meter, or null (with no meter this is the only attribute) |

**Which half-hours count.** Those where Amber's demand window flag (the
forecast interval covering now) was on for most of it. When the flag was not
readable at all, the configured demand window decides: the half-hour counts
when more than half of it is inside. Amber's flag is read even with the "Demand
Window From Amber" switch off (that switch steers planning; this sensor follows
billing), and the "Demand Window Block" switch changes nothing here either.

**Late meters.** Cloud-fed meters report a few minutes after the energy was
used. The delay is taken as half of the meter's own measured report interval
(150 s for a meter reporting every five minutes, close to zero for one
reporting every few seconds), and the meter is read at each half-hour mark plus
that delay, interpolating between reports. A half-hour's figure therefore
appears a few minutes after it ends. It is an estimate: with a five-minute
meter it is usually within about 0.2 kW, and can be out by about 1 kW when a
large load switches close to a half-hour mark or the meter misses reports for
10 to 15 minutes. A meter that reports exact readings, but only every few
minutes, would be read too late by half that interval. A meter that counts in
1 kWh steps can be out by 2 kW.

**Assumption.** A meter that stays available and reports no change has imported
nothing. If a jump later shows otherwise, the half-hours it spans are recounted
as incomplete. The exception is a first step of up to 0.5 kWh after such a
silence, from a meter watched throughout and already seen to report changes less
than 15 minutes apart: it is read as a load that has just begun. If that energy
in fact built up over the silence, one half-hour is up to 1 kW too high and
earlier ones up to 1 kW too low, with nothing marked.

**Meter faults.** A step down, a rise faster than 80 kW (more than a 100 A
three-phase supply can carry) and a jump straight back within 6 hours of a step
down are not counted as import: the half-hours they touch are incomplete. On a
meter without `last_reset` its daily restart is a step down, so a load in the
next 6 hours that passes the old total in one step can leave that half-hour
incomplete. After more
than 15 minutes without a report, an unchanged value (often an old one restored
after a restart) is not believed until it has held for 15 minutes more.

Two faults cannot be told from real use. A frozen meter that keeps re-reporting
one value, then catches up, puts the whole catch-up into one half-hour. A value
that is too high, but within the 80 kW limit, can set the peak before the meter
corrects itself. Both read high.

The peak and the half-hour in progress are stored and survive restarts and
reloads. A half-hour is lost when its start or end falls in a gap of more than
15 minutes between meter reports with energy used in it, apart from the small
first step above.

**Example Data:**
```
State: 3.2
Attributes:
  half_hour_start: 2026-01-15T17:30:00+11:00
  estimated_cost: 19.84
  billing_period_start: 2026-01-01
  incomplete_half_hours: 0
  peak_is_lower_bound: false
  tracking_since: 2025-12-18T09:12:04+11:00
  meter_delay_seconds: 150
  meter_entity: sensor.my_home_grid_imported
```

**Icon:** `mdi:transmission-tower-import`

---

## Binary Sensors

### 1. binary_sensor.localshift_demand_window

**Purpose:** Whether the demand window is currently active.

**State:** `on` if within demand window, `off` otherwise

**Example Data:**
```
State: off
```

**Configuration:** Uses `demand_window_start` and `demand_window_end` options (default 15:00-21:00)

---

### 2. binary_sensor.localshift_price_spike_coming

**Purpose:** Whether a price spike is forecast within the lookahead window.

**State:** `on` if spike detected in forecast, `off` otherwise

**Example Data:**
```
State: off
Attributes:
  max_forecast_price: 0.0
  max_buy_forecast_price: 0.0
```

---

### 3. binary_sensor.localshift_price_expensive_coming

**Purpose:** Whether an expensive period is forecast within lookahead.

**State:** `on` if any price exceeds `max_precharge_price`, `off` otherwise

**Example Data:**
```
State: off
```

---

### 4. binary_sensor.localshift_discharge_forced

**Purpose:** Whether battery is currently force discharging.

**State:** `on` when `operation_mode == autonomous` AND `backup_reserve < 11`

**Example Data:**
```
State: off
```

---

### 5. binary_sensor.localshift_charge_forced

**Purpose:** Whether battery is currently force charging (backup mode at 3.3kW).

**State:** `on` when `operation_mode == backup`

**Example Data:**
```
State: on
```

---

### 6. binary_sensor.localshift_charge_boost

**Purpose:** Whether battery is currently boost charging at 5kW.

**State:** `on` when `operation_mode == autonomous` AND `backup_reserve > 99`

**Example Data:**
```
State: off
```

---

### 7. binary_sensor.localshift_solar_can_reach_target

**Purpose:** Whether solar forecast can fill battery to target by demand window.

**State:** `on` if Solcast forecast shows sufficient solar to reach target SOC before DW. This is the raw forecast, not discounted by forecast accuracy.

**Attributes:**
- `dw_entry_gate` - Result of the test that `switch.localshift_allow_dw_entry_under_target` is gated on (#1271): solar alone, discounted by forecast accuracy, reaches the target inside the demand window. `false` whenever the switch is off. This can be `false` while the state is `on`: the planner then ignores the switch
- `dw_entry_gate_soc_pct` - The accuracy-discounted peak solar-only SOC (%) inside the demand window that the gate compared with the target. Published whether or not the switch is on. Null if no demand window
- `forecast_accuracy` - The solar forecast accuracy (0-1) the discount used

**Example Data:**
```
State: on
dw_entry_gate: false
dw_entry_gate_soc_pct: 71.5
forecast_accuracy: 0.29
```

---

### 8. binary_sensor.localshift_charge_boost_needed

**Purpose:** Whether 5kW boost charging is needed (3.3kW insufficient).

**State:** `on` if time remaining before DW is insufficient to reach target at 3.3kW

**Example Data:**
```
State: off
```

---

### 9. binary_sensor.localshift_excess_solar_available

**Purpose:** Simple ON/OFF trigger for basic automations - excess solar available.

**State:** `on` when excess solar is available and safe to add load, `off` otherwise. Stays `off`, with no surplus reported, while the load power sensor is unreadable (#1312)

**Example Data:**
```
State: off
Attributes:
  current_excess_kw: 0.26
  battery_soc: 33.9
  battery_charging: true
  can_add_load_now: false
  safe_additional_load_kw: 0.0
```

**Icon:** Dynamic (solar-power-variant when on, solar-power-variant-outline when off)

---

### 10. binary_sensor.localshift_tesla_override_active

**Purpose:** Whether Tesla has taken control of the Powerwall (Storm Watch, Grid Event, VPP).

Added in Issue #110 to provide visibility into when Tesla has override control.

**State:** `on` when Tesla has control, `off` otherwise

**Example Data:**
```
State: off
Attributes:
  operation_mode: autonomous
  backup_reserve: 10.0
  description: Tesla is not overriding control
```

**Icon:** Dynamic (shield-alert when active, shield-check when inactive)

**Use Case:** When this sensor is `on`, LocalShift automation will pause and wait for Tesla to release control. No need to manually intervene.

---

### 11. binary_sensor.localshift_amber_demand_window (Issue #300)

**Purpose:** Demand window status from Amber Express integration.

Added in Issue #300 to provide real-time demand window detection from Amber Express.

**State:** `on` when Amber Express demand window is active, `off` otherwise

**Example Data:**
```
State: on
```

**Icon:** Dynamic (clock-alert when on, clock-check when off)

---

### 12. binary_sensor.localshift_battery_not_following

**Purpose:** Says when the battery is, or may be, not doing what it was set to, so a healthy-looking optimizer run is not read as a plan being followed (issues #1277, #1418).

**Report only.** LocalShift plans and commands exactly as it did before while this is on, and writes nothing to the Powerwall because of it. It sends no notification.

**State:** `on` (device class `problem`) while either condition holds:

| `reason` | Condition |
|----------|-----------|
| `self_draining` | The battery is discharging more than 1 kW and the site is exporting more than 1 kW while the export setting is `pv_only` or `never`, with operation mode and export setting unchanged for 10 minutes, for 3 minutes. LocalShift's own exports set `battery_ok`, so they do not count. Once on, it stays on through a mode change while the battery keeps draining |
| `storm_watch` | Tesla Storm Watch is active. Tesla says the Powerwall charges to maximum capacity and Storm Watch remains active until the weather event ends, and that you can opt out of a storm in the Tesla app ([Tesla Storm Watch](https://www.tesla.com/en_au/support/energy/powerwall/mobile-app/storm-watch), as cited on issue #1418, 24 Dec 2026). Storm Watch does not prove the battery is not following, only that it may not be. It takes priority over `self_draining` |

It turns `off` once neither condition has been seen for 5 minutes. A reading that is unavailable or stale is never treated as a problem. It is checked once a minute, so a drain shorter than about 4 minutes can be missed, and it starts `off` after a restart, so a drain already under way is reported about 13 minutes later.

**Attributes:**
- `reason` - `self_draining`, `storm_watch` or null
- `since` - When the current `reason` started, or null
- `description` - The same in a sentence

**Not covered:** a battery that drains into the house without exporting, one that ignores a charge without discharging, and one that sits idle while solar is exported.

---

## Switches

### 1. switch.localshift_automation_enabled

**Purpose:** Master toggle for all automation.

**Default:** ON

**Example Data:**
```
State: on
```

**Behavior:**
- ON: State machine evaluates and controls battery
- OFF: Returns to self consumption, no commands sent
- Mirrors `select.localshift_battery_mode`: picking a manual mode there turns this switch OFF, picking `automatic` turns it ON

---

### 2. switch.localshift_spike_discharge_enabled

**Purpose:** On/off for automatic spike export (Issue #1120): exporting the current interval on a genuine price spike, and starting that export without the 2-minute debounce.

**Default:** OFF. Turn it on deliberately once you trust it: spike export has not yet run on a real spike.

**Upgrading:** the release that made OFF the default turns this switch OFF once on existing installs, whatever it was before (they had it ON, the old default). That runs as a config entry migration (1.1 -> 1.2) and logs a warning; after it, the switch keeps whatever you set across restarts.

**Example Data:**
```
State: off
```

**Behavior:**
- ON: the current interval can be judged a genuine spike. In `self_consumption` optimisation mode (the default) that is what lets the planner export when the feed-in price is below the same interval's buy price, which on Amber prices is always: the feed-in price must be at least 4x the horizon's median buy price, beat the dearest buy price in the next 12 hours after round-trip losses plus `export_price_margin`, and not be beaten by a later interval of the same spike. A spike that is only forecast is never planned as an export. In either optimisation mode, an export start on such a spike skips the 2-minute export debounce once Amber has confirmed the price.
- OFF: no interval is ever judged a spike. `self_consumption` mode goes back to the same-interval test alone (feed-in price at least the buy price plus `export_price_margin`), so on Amber prices it holds through a spike. `arbitrage` mode still exports any positive feed-in price, as it always did, but every export start waits out the 2-minute debounce. This is the behaviour from before the spike-export rule existed.
- Flipping the switch re-runs the planner and grants a fresh mode decision straight away, like any other LocalShift switch or number, so it does not wait for the next price change.
- `spike_export.enabled` on `sensor.localshift_optimizer_summary` shows the state the planner last ran with.
- The export itself is the planner's `proactive_export` mode, with the load-sized export floor and reserve leash unchanged. This switch does not control the `spike_discharge` battery mode: automatic operation never selects it, it is only entered by picking it by hand on `select.localshift_battery_mode`, a manual pick ignores this switch, and a manual spike discharge has no price-aware exit (it runs until another mode is picked or the manual override times out).

---

### 3. switch.localshift_spike_discharge_conservative

**Purpose:** Enable conservative spike discharge mode.

**Default:** OFF

**Example Data:**
```
State: on
```

**Behavior:**
- ON: During spike discharge, calculates a dynamic reserve SOC to ensure battery can survive the spike period without depleting below minimum target SOC
- OFF: Standard spike discharge with fixed minimum reserve

---

### 4. switch.localshift_dry_run

**Purpose:** Log decisions without sending commands.

**Default:** OFF

**Example Data:**
```
State: off
```

**Behavior:**
- ON: All mode changes logged but not executed
- OFF: Normal operation, commands sent to Powerwall

---

### 5. switch.localshift_demand_window_block

**Purpose:** Block grid charging during demand window.

**Default:** ON

**Example Data:**
```
State: on
```

**Behavior:**
- ON: Grid charging blocked during demand window
- OFF: Grid charging allowed during demand window

---

### 6. switch.localshift_allow_dw_entry_under_target

**Purpose:** Allow demand window entry when SOC is under target but solar can reach it.

**Default:** OFF

**Example Data:**
```
State: on
```

**Behavior:**
- ON: Enter demand window mode even if SOC < target, if solar forecast shows target can be reached
- OFF: Only enter demand window mode when SOC >= target

---

### 7. switch.localshift_demand_window_from_amber

**Purpose:** Take the demand window from Amber Express's per-interval `demand_window` flag instead of the clock (issue #1104). Ausgrid's demand charge is seasonal: every day for residential customers, working weekdays only for small business, and a retailer can set its own windows, so Amber's flag is the source of truth. The configured clock window, by contrast, applies every day of the year.

**Default:** OFF

**Behavior:**
- ON: a slot whose general-price forecast entry carries a boolean `demand_window` is a charge-window slot exactly when that flag is true, and only charge-window slots ban grid import (and the negative-FIT demand-window export guard). The deadline is separate: when a flagged window opens ahead it is the deadline (entry, 95% target, terminal penalty, water level, urgency window, hard floor and backstops, as before); on a day with no flagged window ahead (off-season, or any day the tariff does not charge) the deadline is the first expensive run of slots in the price and load forecast, with a target sized to that block's load (`engine/price_block.py`, `docs/PRICE_BLOCK_TARGET.md`). Import is not banned inside a price block. `binary_sensor.localshift_demand_window` (Demand Block execution and the no-charge-into-window guards) follows the flag on the interval covering now. A slot without the flag (base Amber pricing, Express unavailable, the synthetic slot 0) keeps the configured clock window. The exception is the 30-minute padding the state reader appends to reach 24 hours (`source_type: extended`, usually one slot because Express's feed ends seconds short of 24 hours): it may continue a window the feed opened, but it never opens one, so it cannot put a window entry and a 95% target at the end of the horizon on a day Express flagged nothing. Execution (`binary_sensor.localshift_demand_window`) still uses the clock for any unflagged interval covering now.
- OFF: the configured clock window, every day.

The plan chart (`custom:localshift-plan-timeline`) shades the slots the plan treated as demand-window slots, from `is_demand_window` on `sensor.localshift_optimizer_plan_detailed` decisions.

---

### 8. switch.localshift_notifications_enabled

**Purpose:** Enable all LocalShift notifications (consolidated switch).

**Default:** ON

**Controls:**
- Mode transition notifications (e.g., spike discharge started, grid charging active)
- Daily summary notifications (end-of-day cost and energy report)
- Manual action notifications (when force charge/discharge buttons are pressed)
- Alert notifications (health check corrections, automation disabled, errors)

**Example Data:**
```
State: on
```

**Behavior:**
- ON: All notification types are sent
- OFF: All notifications are silenced (useful if you automate on other entities and don't want notification spam)

---

### 9. switch.localshift_planner_knows_current_mode

**Purpose:** Tell the planner which mode the battery is in now, so that changing it in the first slot of a plan costs the switching penalty (Issue #1158).

**Default:** OFF (on a fresh install, and on an existing install that has no stored state for it)

**Example Data:**
```
State: off
```

**Behavior:**
- OFF: the planner plans as if the battery had no current mode. The slot-0 switching penalty never applies, which is how every plan was made before this switch existed. `number.localshift_switching_penalty` and `number.localshift_switching_penalty_per_kwh` then do nothing on the plan the battery follows.
- ON: the mode LocalShift last committed is mapped to a planner action (self consumption to hold, grid charging to grid charge, boost charging to boost charge, proactive export and spike discharge to export) and passed to the planner. A plan whose first slot is a different action pays the switching penalty for that slot. Manual and demand-block modes have no planner action, so no penalty applies while in them.
- Flipping the switch re-runs the planner like any other LocalShift switch.
- The replay comparison of plans with it on and off is attached to the PR that added it; read that before turning it on.

---


## Numbers (Configuration Thresholds)

> **Note:** These entities have `entity_category="config"` and are hidden from the main dashboard by default. Access them via:
> - Device → Configuration section
> - Settings → Devices & Services → LocalShift → Configure → Advanced

### 1. number.localshift_cheap_price_percentile

**Purpose:** Percentile of near-term forecast prices used as base cheap threshold.

| Property | Value |
|----------|-------|
| Range | 5-50% |
| Default | 25% |
| Unit | % |

**Example Data:**
```
State: 25.0
```

---

### 2. number.localshift_max_pre_charge_price

**Purpose:** Maximum price willing to pay for grid charging when urgent.

| Property | Value |
|----------|-------|
| Range | $0.00-$0.50/kWh |
| Default | $0.20/kWh |
| Unit | $/kWh |

**Example Data:**
```
State: 0.18
```

---

### 3. number.localshift_battery_target

**Purpose:** Target SOC for demand window.

| Property | Value |
|----------|-------|
| Range | 50-100% |
| Default | 100% |
| Unit | % |

**Example Data:**
```
State: 95.0
```

---

### 4. number.localshift_minimum_target_soc

**Purpose:** Minimum SOC maintained during discharge modes.

| Property | Value |
|----------|-------|
| Range | 5-30% |
| Default | 20% |
| Unit | % |

**Example Data:**
```
State: 10.0
```

---

### 5. number.localshift_target_shortfall_penalty

**Purpose:** Penalty per percentage-point below demand window target SOC.

| Property | Value |
|----------|-------|
| Range | $0.000-$0.100/%-point |
| Default | $0.015/%-point |
| Unit | $/%-point |

**Tuning Guide:**
- **Increase** to force earlier/more aggressive grid charging to hit target
- **Decrease** to rely more on solar (wait longer before grid charging)
- **$0.000** disables demand window target enforcement (not recommended)

**Impact:** Lower values (e.g., $0.015 vs $0.030) reduce overnight grid charging urgency.

**Example Data:**
```
State: 0.015
```

---

### 6. number.localshift_min_cycle_saving

**Purpose:** Minimum saving over holding ($/kWh charged) required to justify cycling the battery via a grid charge. Rules out "micro" arbitrage (charging cheap to shave a marginally higher later price for a few c/kWh) while preserving genuine pre-charge and price-spike capture.

| Property | Value |
|----------|-------|
| Range | $0.00-$1.00/kWh |
| Default | $0.25/kWh |
| Unit | $/kWh |

**How it works:** Applied as a hard feasibility skip in the DP action loop (`core._compute_best_action`). A grid charge is dropped when it beats simply holding by a positive but sub-threshold margin (`hold_total_cost - charge_total_cost < min_cycle_saving × charge_kwh`). Because the margin is the DP's real cost difference, it already credits evening-peak avoidance, the demand-window target, and backup readiness via `future_cost` — so target-seeking pre-charge and genuine spikes are unaffected, and (unlike a soft penalty) it cannot be "paid through".

**Tuning Guide:**
- **$0.00** disables the gate (legacy behaviour).
- **~$0.10** blocks only the thinnest arbitrage; keeps ordinary evening pre-charge.
- **~$0.25** (default) also skips marginal evening coverage; cycles only for clearly worthwhile savings and spikes.
- **Higher** reserves cycling for large savings / genuine spikes only.

**Example Data:**
```
State: 0.25
```

---

### 7. number.localshift_away_reserve

**Purpose:** Backup reserve (and planner discharge floor) held while [away mode](#away-mode-holiday-mode) is active (docs/holiday-away/plan.md item 4). Sized higher than the everyday 10% reserve so an outage while the house is empty doesn't take the cameras, network and Home Assistant down with it.

| Property | Value |
|----------|-------|
| Range | 10-80% |
| Default | 30% |
| Unit | % |

**How it works:** While the [away entity](#away-mode-holiday-mode) is on, the SELF_CONSUMPTION/DEMAND_BLOCK backup reserve is `max(this value, preserve_soc or 10)`, HOLD's reserve is `max(this value, minimum_target_soc, fresh SOC)`, and PROACTIVE_EXPORT's dynamic reserve floors at `max(this value, minimum_target_soc)` instead of `minimum_target_soc` alone. The planner mirrors the same floor as a discharge feasibility rule (`OptimizerConfig.discharge_floor_pct`, `docs/PLANNING_MODEL.md`), so it never plans a discharge below the away reserve either. It never unlocks grid charging to reach the reserve; the one place it adds an action is the negative-FIT avoidance branch, where the raised landing clamp can admit a proactive export down to the away floor. The planner floor applies from the next cycle after away changes. The hardware reserve re-steps within about a minute (logged as `AWAY reserve stepped X% -> Y%`, and `AWAY reserve released Y% -> X%` when away ends) without waiting for a mode change in SELF_CONSUMPTION, DEMAND_BLOCK and PROACTIVE_EXPORT; HOLD's reserve is set when HOLD is entered. Moving this slider mid-trip re-steps the hardware reserve the same way. The reserve can be written above the current SOC (a trip that starts low), and the Powerwall may then top up to it from the grid if Tesla re-enables grid charging; that is accepted, since the reserve is there for outage cover.

**Firmware clamp:** the Tesla firmware silently resets backup-reserve values 81-99% to 80% (`BACKUP_RESERVE_MAX_VALID`), so this entity's own maximum is 80% rather than allowing a value the hardware would rewrite underneath it.

**Example Data:**
```
State: 30.0
```

---

### 8. number.localshift_load_shift_window_margin

**Purpose:** Inside the demand window, how much energy the battery must still have above the minimum SOC at the window's end before the load-shift signal stops reading `REDUCE_LOAD` (#1390).

| Property | Value |
|----------|-------|
| Range | 0-5 kWh |
| Default | 1 kWh |
| Unit | kWh |

**How it works:** `sensor.localshift_load_shift_signal` reads `REDUCE_LOAD` in the window only when `window_spare_kwh` is under this margin, else `HOLD`. A higher margin backs off earlier and more often; 0 backs off only once the signal's estimate shows an actual shortfall. See `docs/LOAD_SHIFTING_GUIDE.md`.

**Example Data:**
```
State: 1.0
```

---

## Selects (Mode Control)

### 1. select.localshift_battery_mode

**Purpose:** Select battery operating mode for manual control.

Added in Issue #382 to replace manual control buttons with a single select entity.

**Options:**

| Option | Description |
|--------|-------------|
| `automatic` | Enable automation — optimizer controls mode selection |
| `self_consumption` | Default — battery powers house, grid used as needed |
| `grid_charging` | Force charging from grid at 3.3kW (backup mode) |
| `boost_charging` | Force charging at 5kW (autonomous + reserve=100%) |
| `spike_discharge` | Force discharging to export (manual only: automatic operation never selects it, and it has no price-aware exit) |
| `proactive_export` | Exporting battery before negative FIT periods |

**Behavior:**
- When automation is ON: Select displays the actual mode from the optimizer (`self_consumption`, `grid_charging`, `demand_block`, `hold`, etc.)
- When automation is OFF: Select displays the user's manually chosen mode
- When user selects a mode (not "automatic"): Automation disables, user's choice is applied
- When user selects "automatic": Automation enables, optimizer takes control

**Displayed Values:** The select may show modes not in the options list (e.g., `demand_block`, `hold`) when the optimizer transitions to internal states. This reflects the actual system state.

**Example Data:**
```
State: spike_discharge
State: demand_block  (internal optimizer mode, shown when automation ON)
```

**Use Case:** Manual control of battery mode. Select a mode to disable automation and apply that mode to the battery. Select "automatic" to return to automated control. Use `switch.localshift_automation_enabled` to toggle automation directly.

---

### 2. select.localshift_optimization_mode

**Purpose:** Select optimizer objective strategy.

Added in Issue #406 to allow runtime switching between self-consumption and arbitrage objectives.

**Options:**

| Option | Description |
|--------|-------------|
| `self_consumption` | Prioritize keeping battery energy for household load; only export when profitable versus retained value |
| `arbitrage` | Prioritize buy-low/sell-high behavior across available forecast slots |

**Behavior:**
- Updates integration option `optimization_mode`
- Triggers immediate recompute/evaluate cycle
- Changes planner objective and action feasibility

**Example Data:**
```
State: self_consumption
```

**Use Case:** Tune optimizer behavior to match household strategy without editing YAML or restarting Home Assistant.

---

## Buttons (Utility Controls)

### 1. button.localshift_update_forecast

**Action:** Re-read the load history and update the forecast.

**Effect:** Reads the load history again (waiting up to 60 seconds), then regenerates the forecast. The old load profile stays in use until the new one has loaded. If the read fails, times out or returns too little data, the forecast is still updated and the press reports an error, so an automation calling `button.press` stops there unless it sets `continue_on_error`.

**Use Case:** Manually refresh forecast data after external changes or for debugging.

**Example Data:**
```
State: 2026-02-24T02:32:04+00:00 (last pressed)
```

---

### 2. button.localshift_reset_decision_telemetry

**Action:** Discard the recorded decisions and the weather-correlation history.

**Effect:**
- Clears decision tracker state
- Clears recent decision log
- Resets performance metrics
- Returns learning status to "observing" phase

**Use Case:** Start fresh after significant household changes, or if the system has learned sub-optimal parameters.

**Note:** This clears decision history and metrics, not all learned parameters.

---

## Entity Relationships

```
External Inputs (Teslemetry/Amber/Solcast)
         │
         ▼
    Coordinator
         │
         ├─► State Reader (reads entities)
         │
         ├─► Computation Engine (computes derived values)
         │         │
         │         ├─► Forecast Computer
         │         ├─► Cost Tracker
         │         └─► State Machine (determines desired mode)
         │
         └► Battery Controller (executes commands)
                   │
                   └► Teslemetry (controls Powerwall)

Sensors/Binary Sensors display computed values
Switches/Numbers control configuration
Selects provide manual mode control
Buttons trigger utility actions
```

---

## Phase 5 Migration (#447)

### Entity Renames

The following entity IDs were changed in Phase 5 when migrating to the DP optimizer:

| Old Entity ID | New Entity ID | Notes |
|--------------|---------------|-------|
| `sensor.localshift_forecast_daily` | `sensor.localshift_optimizer_plan` | Now reads from DP optimizer decisions |
| `sensor.localshift_forecast_grid` | `sensor.localshift_optimizer_plan_grid` | Now reads projected import/export from optimizer |
| `sensor.localshift_optimizer_shadow_plan` | `sensor.localshift_optimizer_plan_detailed` | Removed "shadow" naming |
| `sensor.localshift_optimizer_shadow_summary` | `sensor.localshift_optimizer_summary` | Removed "shadow" naming |
| `sensor.localshift_optimizer_comparison` | **DELETED** | No legacy planner to compare against |

### Attribute Changes

#### sensor.localshift_optimizer_plan (was forecast_daily)

New attributes structure:
```yaml
slots:
  - slot_idx: 0
    action: "hold"
    reason_code: "IDLE"
    objective_terms:
      import_cost: 0.0
      export_revenue: 0.0
      shortfall_penalty: 0.0
total_slots: 96
forecast_horizon_hours: 24.0
planner: "DP_OPTIMIZER"
```

#### sensor.localshift_optimizer_plan_grid (was forecast_grid)

New attributes structure:
```yaml
projected_import_kwh: 12.5
projected_export_kwh: 8.3
projected_net_cost: 2.45
action_breakdown:
  HOLD: 70
  CHARGE_GRID_NORMAL: 10
  EXPORT_PROACTIVE: 8
  CHARGE_FOR_DEMAND_WINDOW: 8
planner: "DP_OPTIMIZER"
```

### Binary Sensor Notes

`binary_sensor.localshift_solar_can_reach_target` reads `coordinator.data.solar_can_reach_target`, which `_write_optimizer_fields` (`engine/optimizer_facade.py`) copies from the DP optimizer result's `can_solar_reach_target` (terminal shortfall analysis). The `can_solar_reach_target` key in the optimizer summary is a mirror for the contradiction regression test — the entity does not read it.

### Dashboard Migration

If you have dashboards or automations referencing the old entity IDs:

1. **Update entity IDs** in your dashboard YAML/configuration
2. **Update attribute references** - the attribute structures have changed
3. **Remove comparison sensor** - delete any references to `sensor.localshift_optimizer_comparison`

---

## Debugging Tips

1. **Start with `select.localshift_battery_mode`** — This shows the current battery mode and allows manual control. When automation is enabled, it displays the automated mode; when disabled, you can manually select modes.

2. **Check binary sensors** — They show the conditions being evaluated:
   - `demand_window` — Are we in peak hours?
   - `price_spike_coming` — Is a spike coming?
   - `solar_can_reach_target` — Can solar fill the battery?
   - `excess_solar_available` — Is there excess solar for load shifting?

3. **Look at attributes** — Many sensors have extra diagnostic attributes:
   - `forecast_prices` shows price thresholds
   - `cost_electricity_net` shows cost breakdown
   - `forecast_battery` shows predicted SOC
   - `excess_solar_kwh` shows detailed excess calculations

4. **Use decision log** — `sensor.localshift_decision_log` shows the last 10 mode changes with reasons.

5. **Enable dry run** — Use `switch.localshift_dry_run` to test without affecting the battery.

6. **Monitor load shift signal** — Use `sensor.localshift_load_shift_signal` for simple automation triggers.

7. **Check forecast diagnostics** — `sensor.localshift_forecast_diagnostics` contains debug fields and consumption profile information for troubleshooting forecast accuracy.
