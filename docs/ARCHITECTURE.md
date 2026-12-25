# LocalShift Integration - System Architecture

## Overview

The LocalShift integration optimizes Tesla Powerwall battery charging/discharging based on:
- Amber Electric spot prices (5-minute intervals)
- Solcast solar forecasts (30-minute intervals)  
- Tesla Powerwall state (via Teslemetry)
- Household consumption patterns
- Decision telemetry recorded from past decisions

## System Design Goals

The architecture was designed to solve several problems from the original YAML-based automation:

1. **Eliminate "stuck state" bugs** — A state machine evaluates on every change to prevent edge cases where the battery could get stuck in a state.

2. **Single source of truth** — All mode decisions flow through one priority chain, not spread across 18 independent automations.

3. **Testable** — Python code is far easier to test than YAML automations.

4. **Configurable** — No more editing YAML for threshold changes. All options available via UI.

5. **Observable** — Extensive sensors and logging for debugging.

6. **Data-driven optimization** — Use dynamic programming (DP) to compute optimal charging schedules.

## High-Level Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                        HOME ASSISTANT CORE                                   │
│                                                                              │
│  ┌──────────────────────────────────────────────────────────────────────┐  │
│  │                    LocalShift Integration                        │  │
│  │                                                                       │  │
│  │  ┌─────────────┐    ┌─────────────┐    ┌─────────────────────────┐  │  │
│  │  │  Config    │    │   Entity   │    │   Coordinator            │  │  │
│  │  │  Flow      │───▶│   Platform │───▶│   (LocalShiftCoordinator)│  │  │
│  │  │            │    │   (sensor, │    │                         │  │  │
│  │  │            │    │    binary,  │    │   - Tiered tick       │  │  │
│  │  │            │    │    switch, │    │     scheduling        │  │  │
│  │  │            │    │    number, │    │   - Event evaluation   │  │  │
│  │  │            │    │    select, │    │   - Entity subscriptions│  │  │
│  │  │            │    │    button) │    │                         │  │  │
│  │  └─────────────┘    └─────────────┘    └───────────┬───────────┘  │  │
│  │                                                      │              │  │
│  │          ┌───────────────────────────────────────────┼──────────────┤  │
│  │          │                                           │              │  │
│  │          ▼                                           ▼              │  │
│  │  ┌─────────────────────────────────────────────────────────────────┐│  │
│  │  │                      Core Services                            ││  │
│  │  │                                                                 ││  │
│  │  │  ┌─────────────────┐  ┌──────────────────┐  ┌───────────────┐ ││  │
│  │  │  │ Evaluation     │  │ Computation      │  │   State       │ ││  │
│  │  │  │ Dispatcher     │─▶│   Engine         │─▶│   Machine     │ ││  │
│  │  │  │                 │  │                  │  │               │ ││  │
│  │  │  │ - State change │  │ - Prepares       │  │ - Evaluates   │ ││  │
│  │  │  │   triggers     │  │   forecasts      │  │   desired     │ ││  │
│  │  │  │ - Stale price  │  │ - Runs optimizer │  │   mode        │ ││  │
│  │  │  │ - Load deviat. │  │ - Computes plan │  │ - Applies     │ ││  │
│  │  │  │ - Solar events │  │                  │  │   commands    │ ││  │
│  │  │  └─────────────────┘  └────────┬─────────┘  └───────────────┘ ││  │
│  │  │                                │                               ││  │
│  │  │                                ▼                               ││  │
│  │  │              ┌─────────────────────────────────────────┐     ││  │
│  │  │              │         Optimizer Engine (DP)           │     ││  │
│  │  │              │                                          │     ││  │
│  │  │              │  ┌─────────────────────────────────────┐ │     ││  │
│  │  │              │  │  OptimizerFacade                   │ │     ││  │
│  │  │              │  │  - Slot building                   │ │     ││  │
│  │  │              │  │  - Solar/cloud corrections        │ │     ││  │
│  │  │              │  │  - Planner execution               │ │     ││  │
│  │  │              │  │  - Runtime mode assignment         │ │     ││  │
│  │  │              │  └─────────────────────────────────────┘ │     ││  │
│  │  │              │                                          │     ││  │
│  │  │              │  ┌─────────────┐ ┌─────────────┐ ┌──────┐ │     ││  │
│  │  │              │  │ constraints │ │    cost     │ │types │ │     ││  │
│  │  │              │  │  (feasible) │ │ (penalties) │ │      │ │     ││  │
│  │  │              │  └─────────────┘ └─────────────┘ └──────┘ │     ││  │
│  │  │              │                                          │     ││  │
│  │  │              │  ┌─────────────────────────────────────┐ │     ││  │
│  │  │              │  │  optimizer_dp.py                   │ │     ││  │
│  │  │              │  │  - Dynamic programming solver       │ │     ││  │
│  │  │              │  │  - feasible_actions()               │ │     ││  │
│  │  │              │  │  - stage_cost()                      │ │     ││  │
│  │  │              │  │  - terminal_cost()                  │ │     ││  │
│  │  │              │  └─────────────────────────────────────┘ │     ││  │
│  │  │              └─────────────────────────────────────────┘     ││  │
│  │  └─────────────────────────────────────────────────────────────────┘│  │
│  │                                          │                          │  │
│  │     ┌────────────────────────────────────┼────────────────────────┐  │  │
│  │     │                                    ▼                        │  │  │
│  │     │  ┌─────────────────────────────────────────────────────────┐│  │  │
│  │     │  │                    Forecast System                     ││  │  │
│  │     │  │                                                          ││  │  │
│  │     │  │  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌────────┐ ││  │  │
│  │     │  │  │  load.py │  │ solar.py │  │ accuracy│  │ pipeline│ ││  │  │
│  │     │  │  │          │  │          │  │         │  │        │ ││  │  │
│  │     │  │  │ Load     │  │ Solar    │  │ Forecast │ │Orchestr.│ ││  │  │
│  │     │  │  │ forecast │  │ forecast │  │ accuracy │ │        │ ││  │  │
│  │     │  │  └──────────┘  └──────────┘  └──────────┘  └────────┘ ││  │  │
│  │     │  │                                                          ││  │  │
│  │     │  │  ┌──────────────┐  ┌──────────────┐                    ││  │  │
│  │     │  │  │load_deviation│  │ solar_events │                    ││  │  │
│  │     │  │  │  (1-min tick)│  │ (mid-day     │                    ││  │  │
│  │     │  │  │              │  │  re-opt)     │                    ││  │  │
│  │     │  │  └──────────────┘  └──────────────┘                    ││  │  │
│  │     │  └─────────────────────────────────────────────────────────┘│  │  │
│  │     │                                                               │  │  │
│  │     │  ┌─────────────────────────────────────────────────────────┐│  │  │
│  │     │  │                  Decision Telemetry                     ││  │  │
│  │     │  │                                                          ││  │  │
│  │     │  │            ┌─────────────┐  ┌──────────────┐            ││  │  │
│  │     │  │            │  outcomes   │  │  telemetry   │            ││  │  │
│  │     │  │            │ (decision   │  │ (record set  │            ││  │  │
│  │     │  │            │  recording) │  │  + storage)  │            ││  │  │
│  │     │  │            └─────────────┘  └──────────────┘            ││  │  │
│  │     │  └─────────────────────────────────────────────────────────┘│  │  │
│  │     │                                                               │  │  │
│  │     └───────────────────────────────────────────────────────────────┘  │  │
│  │                                                                       │  │
│  │  External Integrations (read):                                       │  │
│  │  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐                        │  │
│  │  │  Teslemetry │  │   Amber     │  │   Solcast  │                        │  │
│  │  │             │  │   Electric  │  │            │                        │  │
│  │  │  Powerwall  │◀─│   Pricing  │◀─│   Solar    │                        │  │
│  │  │   control   │  │   forecasts │  │  forecasts │                        │  │
│  │  └──────┬──────┘  └──────┬──────┘  └─────┬──────┘                        │  │
│  │         │                 │                  │                               │  │
│  │         ▼                 ▼                  ▼                               │  │
│  │  ┌─────────────────────────────────────────────────────────────────────┐    │
│  │  │                     TESLA POWERWALL HARDWARE                        │    │
│  │  │                                                                     │    │
│  │  │   ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌───────────────┐    │    │
│  │  │   │   Solar  │  │   Grid   │  │ Battery  │  │    Home      │    │    │
│  │  │   │  Panels  │  │  Import/ │  │  (13.5  │  │   Load       │    │    │
│  │  │   │          │  │  Export  │  │   kWh)   │  │              │    │    │
│  │  │   └──────────┘  └──────────┘  └──────────┘  └───────────────┘    │    │
│  │  └─────────────────────────────────────────────────────────────────────┘    │
│  └──────────────────────────────────────────────────────────────────────────────┘
└─────────────────────────────────────────────────────────────────────────────────┘
```

## Module Structure

```
custom_components/localshift/
├── __init__.py               # Integration entry point, creates coordinator
├── const.py                  # Constants, enums, entity keys, defaults
├── computation_engine.py     # Orchestrates forecast + optimizer execution
│
├── coordinator/              # Data coordination
│   ├── coordinator.py        # LocalShiftCoordinator: tiered ticks, event handling
│   └── data.py               # CoordinatorData, OptimizerResult dataclasses
│
├── engine/                   # DP Optimization engine
│   ├── optimizer_dp.py       # Core DP solver (feasible_actions, stage_cost, terminal_cost)
│   ├── optimizer_facade.py   # Facade: slot building, corrections, planner, runtime mode
│   ├── optimizer_runner.py   # Helpers around a DP optimizer run (library)
│   ├── constraints.py        # Hard constraint functions (feasible_actions)
│   ├── cost.py               # Cost function components (stage_cost, terminal_cost)
│   ├── types.py              # Type definitions (SlotContext, OptimizerConfig, etc.)
│   ├── core.py               # Core optimizer logic
│   ├── outcomes.py           # Decision outcome recording (telemetry only)
│   ├── slots.py              # Slot building (SlotBuilder, SlotBuildMetadata)
│   ├── slot_schedule.py      # Hybrid slot schedule (5-min + 15-min)
│   ├── price_calculator.py  # Price calculations
│   ├── price_signal_engine.py # Price signal orchestration
│   ├── excess_solar.py      # Excess solar detection
│   ├── excess_solar_signals.py # Load shift signals
│   ├── soc_simulator.py     # SOC simulation
│   ├── spike_analyzer.py    # Price spike detection
│   ├── dp_math.py           # DP math utilities
│   ├── weather_diagnostics.py # Weather diagnostics
│   └── utils.py             # Engine utilities
│
├── forecast/                 # Forecasting modules
│   ├── pipeline.py           # Forecast orchestration
│   ├── load.py               # Load forecasting
│   ├── solar.py              # Solar calculations
│   ├── accuracy.py           # Forecast accuracy engine
│   ├── solar_accuracy.py     # Solar accuracy tracking
│   ├── history.py            # Historical data fetching
│   ├── history_store.py      # Forecast history storage
│   ├── bootstrapper.py       # Forecast initialization
│   ├── load_deviation.py     # Real-time load deviation detection (1-min tick)
│   └── solar_events.py       # Mid-day solar re-optimization detection
│
├── integration/              # External integrations
│   ├── controller.py         # Battery controller (Teslemetry)
│   └── client.py             # Powerwall service client
│
├── learning/                 # Decision telemetry + weather correlation
│   ├── telemetry.py          # Decision record set storage
│   ├── correlation.py        # Weather correlation regression + storage facade
│   ├── temperature.py        # Weather forecast fetching/parsing/caching
│   └── anomaly.py            # Weather anomaly detection
│
├── services/                 # Core services
│   ├── evaluation_dispatcher.py # Decides when to trigger re-evaluation
│   ├── notification_service.py  # Notification dispatch
│   └── subscription_manager.py  # Entity subscriptions and timers
│
├── state/                    # State machine
│   ├── machine.py            # StateMachine: state evaluation and transitions
│   ├── mode_configs.py       # Per-mode configuration and executor mapping
│   ├── reader.py             # External entity reader
│   └── validator.py          # Transition validator
│
├── sensors/                  # Sensor implementations (organized by domain)
│   ├── base.py               # Base sensor class
│   ├── pricing.py            # Price-related sensors (3 sensors)
│   ├── forecast.py           # Forecast/optimizer sensors (9 sensors)
│   ├── status.py             # Status/health sensors (8 sensors)
│   ├── optimizer.py          # Optimizer-specific sensors (3 sensors)
│   ├── misc.py               # Miscellaneous sensors (2 sensors)
│   ├── load_deviation.py     # Load deviation sensor (1 sensor)
│   └── cloud_event.py        # Cloud event sensor (1 sensor)
│
├── utils/                    # Shared utilities
│   ├── validation.py         # Entity validation
│   ├── costs.py              # Cost tracking
│   └── entity_configs.py     # Entity configuration helpers
│
├── config_flow.py            # re-exports the flow (hassfest requires this file)
├── flow/                     # HA configuration flow implementation
│   ├── __init__.py           # Config flow entry point
│   ├── schemas.py            # Config schemas
│   └── validators.py        # Config validators
│
├── *.py (HA entity platforms - root level per HA convention)
│   ├── sensor.py             # 30 sensor entities (delegates to sensors/ package)
│   ├── binary_sensor.py      # 10 binary sensor entities
│   ├── switch.py             # 8 switch entities
│   ├── number.py             # 4 number entities
│   ├── select.py             # 2 select entities (Battery Mode, Optimization Mode)
│   └── button.py             # 2 button entities
│
├── manifest.json             # HA manifest
├── strings.json              # Localization strings
└── dashboard.yaml            # Dashboard configuration
```

## Core Components

### LocalShiftCoordinator (`coordinator/coordinator.py`)

The main coordinator that ties all modules together:

- **Tiered tick scheduling**: Fast (1-min), Medium (5-min), Slow (30-min), Daily summary
- **Event handling**: Listens for state changes, prices, forecasts
- **Entity subscriptions**: Manages all HA entity subscriptions
- **Startup bootstrap**: Ensures forecasts are ready before first optimization
- **Listener notification**: Notifies HA of state changes

### EvaluationDispatcher (`services/evaluation_dispatcher.py`)

Decides when to trigger re-evaluation/re-optimization:

- **State change triggers**: When relevant entities change
- **Stale price detection**: When price data becomes stale
- **Load deviation detection**: When load deviates >1kW for 10min or >3kW for 5min
- **Solar event detection**: When significant solar changes occur

### ComputationEngine (`computation_engine.py`)

Orchestrates forecast computation and optimizer execution:

- Prepares forecasts (load, solar, prices)
- Runs the optimizer to compute optimal plan
- Handles errors gracefully with fallback modes

### OptimizerFacade (`engine/optimizer_facade.py`)

Facade for optimizer access:

- **Slot building**: Constructs time slots for optimization
- **Solar/cloud corrections**: Applies bias corrections
- **Planner execution**: Runs the DP planner
- **Runtime mode assignment**: Maps optimizer actions to battery modes with safety gate

### StateMachine (`state/machine.py`)

Evaluates desired operating mode:

- Processes mode decisions
- Applies battery commands via integration controller
- Handles manual overrides

### Integration Controller (`integration/controller.py`)

Interfaces with Tesla Powerwall via Teslemetry:

- Sends charge/discharge commands
- Reads Powerwall state
- Handles rate limiting and retries

### Stale price feed

A feed can stop updating while its price entity stays available. The state reader judges each price by the `end_time` of the newest interval the feed has confirmed (`estimate` not true): too far behind the clock makes `prices_available` False, so the readiness gate falls back as for an unavailable price, and readiness names the price and since when. The price value plays no part, so a flat price never trips it.

The limit is 15 minutes, or the interval length plus 10 minutes where that is longer (40 minutes on a 30-minute site, where a price is final only near the end of its interval). The length comes from the `start_time` and `end_time` of the newest accepted interval. Until a feed has confirmed one price since start, estimates count too, so a site whose prices never lock is not held stale for good.

Limits:

- An entity without a usable, timezone-aware `end_time` is not checked, and one reading without it clears what was remembered. No known source does this.
- Once a price has been confirmed, a source that publishes only estimates for longer than the limit is treated as stale.
- The 30-minute behaviour comes from Amber's API spec, not from a live site.
- On a 30-minute site the 40-minute limit leaves no room for a missed lock: one counts as stale for a while, even after the feed is back.
- If Amber Express's confirmation timeout is as long as the interval, a held price keeps advancing, so a reload during an outage can hide the stuck feed.

Two older signals stay and only report: the dispatcher warns and re-evaluates when the general price has not changed for its threshold, and entity health marks a price "stale" (degraded) after 10 minutes without an update. Neither stops a decision.

## Data Flow

```
1. External entities update (prices, solar, load, battery state)
                      │
                      ▼
2. Coordinator receives state change notification
                      │
                      ▼
3. EvaluationDispatcher checks if re-evaluation needed
   - State change? Stale price? Load deviation? Solar event?
                      │
              ┌───────┴───────┐
              │               │
         No change       Re-evaluate needed
              │               │
              ▼               ▼
         Wait for        ComputationEngine.run()
         next tick              │
                               ▼
                        Forecast pipeline
                        (load, solar, prices)
                               │
                               ▼
                        OptimizerFacade.compute()
                               │
                    ┌──────────┴──────────┐
                    │                     │
              DP solver run          Fallback (error)
                    │                     │
                    ▼                     ▼
              OptimizerResult       SELF_CONSUMPTION mode
                    │                     │
                    └──────────┬──────────┘
                               │
                               ▼
                        StateMachine.apply()
                               │
                               ▼
                        IntegrationController
                        (Tesla Powerwall commands)
```

## Entity Summary

| Platform | Count | Examples |
|----------|-------|----------|
| Sensors | 31 | `sensor.localshift_optimizer_plan`, `sensor.localshift_forecast_battery` |
| Binary Sensors | 11 | `binary_sensor.localshift_charge_boost`, `binary_sensor.localshift_excess_solar_available` |
| Switches | 8 | `switch.localshift_automation_enabled`, `switch.localshift_spike_discharge_enabled` |
| Numbers | 13 | `number.localshift_cheap_price_percentile`, `number.localshift_battery_target` |
| Selects | 2 | `select.localshift_battery_mode`, `select.localshift_optimization_mode` |
| Buttons | 2 | `button.localshift_update_forecast`, `button.localshift_reset_decision_telemetry` |

**Total: 67 entities**

See [ENTITY_REFERENCE.md](ENTITY_REFERENCE.md) for complete entity details.

## State Machine

The state machine evaluates desired operating mode based on:

1. **Optimizer result**: If DP optimizer produces valid plan
2. **Manual override**: User-selected mode via select entity
3. **Price conditions**: Cheap/expensive periods
4. **Solar availability**: Excess solar detection
5. **Battery constraints**: SOC, target, limits

See [PLANNING_MODEL.md](PLANNING_MODEL.md) for optimizer constraint design.

### Restarts and transitions

- **One decision window.** A mode may be re-decided only while the plan is computed for an evaluation that holds the decision token. The window closes before the battery writes start, so a reoptimize that runs during a transition updates the plan and cannot change the mode.
- **Startup grace.** For 30 seconds after a start nothing is commanded. The first evaluation after that re-decides from the inputs it has, even if the price has not moved, and only then commands. Until an evaluation with a real plan has decided (not the fallback for a missing plan or a blocked safety gate), the next one gets the same chance. An export start keeps its 2-minute debounce.
- **A running charge.** It is kept while the plan asks for it, including for the one evaluation in which the price-boundary gap holds back the plan's charge. With no plan it ends at the first evaluation on usable inputs; if inputs are still missing at grace end, nothing is decided and it is left to run until they arrive or the readiness fallback ends it (the listener below still applies).
- **Inferred modes.** The mode found on the hardware at grace end is health-checked against what LocalShift would have written for it, so a healthy grid charge is left alone.
- **Grid-charging listener.** The saved switches apply from the start, before the switch entities load. While automation is on and the mode is not yet established, the listener may leave grid charging on, but never inside the demand window (the configured window, or the provider's flag once a plan has read it), never once the readiness fallback is due, and for at most 4.5 minutes from start. An "on" it ignores is checked again every minute. With automation saved off, the saved manual pick applies at once.

### No optimizer plan

A cycle has no plan when the optimizer builds no slots, cannot use the SOC, raises, or the safety gate blocks its result; so does a cycle in which computing derived values raises (logged once per outage, and nothing but the readiness gate acts on it). A frozen decision with a healthy plan is not one.

Having no plan is a missing input of the readiness gate once it has lasted 10 minutes (`PLAN_MISSING_LIMIT_MINUTES`), and at once for a grid or boost charge inside the demand window. The gate then writes SELF_CONSUMPTION through the same fallback as other readiness outages, without its two-minute hold, and resumes after plans have been back for 60 seconds. Automation readiness reads "not ready" with the time the plan was lost.

- With the Demand Window Block switch off there is no window arm: only the 10-minute limit applies.
- The window is the demand-window flag computed in that cycle; only when computing raised is it judged from the clock and the last flag read.
- If the write is blocked by the control entities or fails, it is retried after 5, 10, 20, then every 30 minutes. While a charge is running inside the demand window it is retried on every evaluation, including while a recovery is being confirmed, and a "Transition Failed" notification is sent once.
- A mode read from the hardware while computing was raising counts as unverified, and is read again after the first cycle that computes.
- A recovery leaves one decision owed until a cycle with a real plan has used it.
- Manual picks, automation off and dry run are untouched (dry run writes nothing).

## Decision Telemetry

Each mode decision is recorded with the conditions at the time and its measured
outcome, and surfaced on `sensor.localshift_learning_decision_history`. Nothing
reads the records back to change behaviour.

The parameter-learning layer that once did — Thompson sampling, pattern
analysis, contextual adjustment, counterfactual scoring — was retired in
September 2026 after it produced no measurable gain. See
[LEARNING_SYSTEM.md](LEARNING_SYSTEM.md) for the evidence and for what would
have to be true to bring it back.

## Demand Peak (read-only)

`sensor.localshift_demand_peak` sits outside the coordinator tick. The sensor
(`sensors/demand.py`) runs on its own one-minute timer, reads the configured
grid import meter and the current forecast interval's demand flag, and keeps
its own Store. The calculation (`utils/demand_peak.py`) has no Home Assistant
calls. Nothing in planning or battery control reads it.

## Related Documentation

- [PLANNING_MODEL.md](PLANNING_MODEL.md) - Optimizer constraint design (MUST READ for engine changes)
- [ENTITY_REFERENCE.md](ENTITY_REFERENCE.md) - Complete entity catalog
- [INDEX.md](INDEX.md) - Documentation index with domain-specific guides
- [DEVELOPER_GUIDE.md](DEVELOPER_GUIDE.md) - Development patterns and conventions
