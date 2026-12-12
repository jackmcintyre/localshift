#!/usr/bin/env python3
"""replay_tesla_hold.py - closed-loop replay of Tesla's midday hold (issue #1282).

The other replay scripts replay one planner snapshot at a time. This one closes
the loop over a whole morning: every minute it feeds the live state into the
real ``OptimizerFacade._assign_active_mode`` (backstops, hold detector, nudge,
solar-only boost) and steps a simple Powerwall model forward on measured solar
and load from Home Assistant history.

Arms:

* ``before`` - #1282 switched off (no solar runway, so every boost allows grid,
  and no hold detector). This should reproduce the live import.
* ``after``  - the #1282 code as shipped.

Powerwall model (each minute, kW):

* self-consumption: charges from surplus up to ``solar_charge_rate_kw``, except
  while Tesla's hold is on (idle at the plateau, surplus exported). The hold
  starts the first time SOC reaches ``--hold-soc`` and lasts until
  ``--hold-release`` (``never`` = Tesla never lets go by itself, the worst case).
* BOOST, solar-only: charges from surplus only, up to the boost rate.
* BOOST, grid allowed: charges at the boost rate; the grid makes up any gap.
* GRID_CHARGING: as BOOST with grid at ``charge_rate_kw``.
Charging runs through the engine's own CV-taper model. Load beyond solar is
served by the battery in self-consumption, by the grid otherwise.

Caveats, both load-bearing:

1. Solar and load are MEASURED, not forecast (Solcast's per-slot history is not
   recorded; see ``export_replay_days.py``). The solar runway therefore has
   perfect foresight. Live, the forecast is bias- and cloud-corrected but can
   still be wrong; when it is, the runway reads None and the grid backstop
   takes over, as the unit tests show.
2. The DP planner is NOT run. The plan's own slot-0 mode is replayed as
   self-consumption, or with ``--plan-charge-from HH:MM`` as GRID_CHARGING from
   that time (what the planner committed live on 8 and 9 Dec). The backstop
   inputs (runway slack, urgency window) are computed from the same engine
   functions the planner publishes them from.

Usage:
    uv run python scripts/replay_tesla_hold.py --history DIR [--day 2026-12-10 ...]

``DIR`` holds one Home Assistant ``/api/history/period`` JSON per day, named
``YYYY-MM-DD.json``, covering the solar, load and SOC sensors below. Fetch it
with ``--fetch`` (read-only; uses the same credentials as export_replay_days).
History is house data: keep it out of the repository.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.localshift.const import BatteryMode  # noqa: E402
from custom_components.localshift.coordinator.data import (  # noqa: E402
    CoordinatorData,
)
from custom_components.localshift.engine.core import DPPlanner  # noqa: E402
from custom_components.localshift.engine.optimizer_facade import (  # noqa: E402
    OptimizerFacade,
)
from custom_components.localshift.engine.solar_topup import (  # noqa: E402
    solar_topup_slack_min,
)
from custom_components.localshift.engine.tesla_hold import (  # noqa: E402
    TeslaHoldDetector,
)
from custom_components.localshift.engine.transitions import (  # noqa: E402
    _tapered_stored_kwh,
)
from custom_components.localshift.engine.types import (  # noqa: E402
    OptimizerConfig,
    SlotContext,
)

TZ = ZoneInfo("Australia/Sydney")
SOC = "sensor.my_home_percentage_charged"
SOLAR = "sensor.my_home_solar_power"
LOAD = "sensor.my_home_load_power"
ENTITIES = (SOC, SOLAR, LOAD)
_FACADE = "custom_components.localshift.engine.optimizer_facade"


def fetch(out: Path, days: list[str]) -> None:
    from scripts.export_replay_days import api_get, load_credentials

    url, token = load_credentials()
    out.mkdir(parents=True, exist_ok=True)
    for day in days:
        start = datetime.fromisoformat(f"{day}T05:00:00").replace(tzinfo=TZ)
        end = start + timedelta(hours=16)
        path = (
            f"/api/history/period/{urllib.parse.quote(start.isoformat())}"
            f"?end_time={urllib.parse.quote(end.isoformat())}"
            f"&filter_entity_id={','.join(ENTITIES)}&minimal_response&no_attributes"
        )
        (out / f"{day}.json").write_text(json.dumps(api_get(url, token, path)))


def per_minute(history: list[list[dict]], entity: str, start: datetime, n: int):
    """Time-weighted value of ``entity`` for each of ``n`` minutes from ``start``."""
    series = next((h for h in history if h and h[0]["entity_id"] == entity), [])
    points = []
    for s in series:
        try:
            points.append((
                datetime.fromisoformat(s["last_changed"]),
                float(s["state"]),
            ))
        except (ValueError, KeyError):
            continue
    out = []
    j, current = 0, points[0][1] if points else 0.0
    for i in range(n):
        t0 = start + timedelta(minutes=i)
        t1 = t0 + timedelta(minutes=1)
        acc, last_t = 0.0, t0
        while j < len(points) and points[j][0] <= t0:
            current = points[j][1]
            j += 1
        k = j
        while k < len(points) and points[k][0] < t1:
            acc += current * (points[k][0] - last_t).total_seconds()
            last_t, current = points[k][0], points[k][1]
            k += 1
        acc += current * (t1 - last_t).total_seconds()
        j = k
        out.append(acc / 60.0)
    return out


def _slots(solar, load, i, dw_min, now, width=5):
    """Planner-shaped 5-minute slots from minute ``i`` to the DW entry."""
    slots = []
    start = i - (i % width)
    for idx, m in enumerate(range(start, dw_min + 1, width)):
        seg_s = solar[m : m + width] or [0.0]
        seg_l = load[m : m + width] or [0.0]
        slots.append(
            SlotContext(
                slot_index=idx,
                timestamp_iso=(now + timedelta(minutes=m - i)).isoformat(),
                slot_interval_minutes=width,
                buy_price=0.2,
                sell_price=0.05,
                solar_kwh=sum(seg_s) / len(seg_s) * width / 60.0,
                consumption_kwh=sum(seg_l) / len(seg_l) * width / 60.0,
                is_demand_window_entry=m >= dw_min,
            )
        )
    return slots


def replay(  # noqa: C901 - one closed loop, kept linear on purpose
    history,
    day,
    arm,
    hold_soc,
    hold_release,
    target,
    margin,
    plan_charge_from,
    forecast_accuracy=1.0,
    ignore_nudge=False,
) -> dict[str, Any]:
    day_start = datetime.fromisoformat(f"{day}T08:00:00").replace(tzinfo=TZ)
    dw_min = 7 * 60  # 15:00
    solar = per_minute(history, SOLAR, day_start, dw_min + 30)
    load = per_minute(history, LOAD, day_start, dw_min + 30)
    soc = per_minute(history, SOC, day_start, 1)[0]
    release_min = (
        None
        if hold_release == "never"
        else (int(hold_release[:2]) - 8) * 60 + int(hold_release[3:])
    )
    plan_from = (
        None
        if plan_charge_from is None
        else (int(plan_charge_from[:2]) - 8) * 60 + int(plan_charge_from[3:])
    )

    cfg = OptimizerConfig(
        optimization_mode="self_consumption",
        demand_window_target_soc_pct=target,
        precharge_runway_margin_min=margin,
        solar_forecast_accuracy=forecast_accuracy,
        max_precharge_price=1.0,
        hard_target_floor=None,
        hard_floor_suppressed_by_solar=True,
    )
    facade = OptimizerFacade()
    if arm == "before":
        facade._tesla_hold = _NeverHeld()
    data = CoordinatorData()
    data.active_mode = BatteryMode.SELF_CONSUMPTION
    data.mode_backstop_allowed = True
    data.general_price = 0.2
    data.optimizer_decisions = []

    hold_on = False
    battery_kw = 0.0
    grid_kw = 0.0
    out = {
        "import_kwh_while_charging": 0.0,
        "import_kwh_total": 0.0,
        "grid_charge_minutes": 0,
        "events": [],
        "soc_at_dw": None,
        "reached_target_at": None,
        "hold_recognised_at": None,
        "nudge_at": None,
        "grid_on_at": None,
    }
    prev_mode = data.active_mode
    for i in range(dw_min):
        now = day_start + timedelta(minutes=i)
        # --- decision, every minute, on the state the sensors would show ---
        data.soc = soc
        data.battery_power_kw = battery_kw
        data.grid_power_kw = grid_kw
        slots = _slots(solar, load, i, dw_min, now)
        tpi = len(slots) - 1
        cfg.terminal_penalty_idx = tpi
        cfg.urgency_window_start_idx = DPPlanner()._determine_urgency_window_start_idx(
            slots, tpi, soc, cfg
        )
        minutes_needed = DPPlanner._boost_minutes_to_close_gap(cfg, soc)
        cfg.precharge_runway_slack_min = (
            None
            if minutes_needed is None
            else (dw_min - i) - slots[0].slot_interval_minutes - minutes_needed
        )
        cfg.precharge_runway_quantum_min = 5.0
        cfg.solar_topup_slack_min = (
            None if arm == "before" else solar_topup_slack_min(slots, cfg, tpi, soc)
        )
        plan_mode = (
            BatteryMode.GRID_CHARGING
            if plan_from is not None and i >= plan_from and soc < target
            else BatteryMode.SELF_CONSUMPTION
        )
        data.mode_decision_allowed = i % 5 == 0  # the token samples on a stride
        with (
            patch(f"{_FACADE}.OptimizerSafetyGate") as gate,
            patch(
                f"{_FACADE}._derive_runtime_apply_plan",
                return_value={"battery_mode": plan_mode.value, "action": "x"},
            ),
            patch(f"{_FACADE}.dt_util.now", return_value=now),
            patch(
                f"{_FACADE}._current_slot_debug_info", return_value=(0, True, "", "", 0)
            ),
        ):
            gate.return_value.check_admission.return_value = SimpleNamespace(
                allowed=True, block_reason=None
            )
            facade._assign_active_mode(
                data,
                SimpleNamespace(terminal_shortfall_pct=0.0, dw_entry_soc_pct=target),
                cfg,
                {},
            )
        if data.tesla_hold_active and out["hold_recognised_at"] is None:
            out["hold_recognised_at"] = now.strftime("%H:%M")
        if data.debug_mode_source == "tesla_hold_nudge" and out["nudge_at"] is None:
            out["nudge_at"] = now.strftime("%H:%M")
        mode = data.active_mode
        if mode != prev_mode:
            grid = "grid off" if data.boost_solar_only else "grid on"
            label = mode.value + (
                f" ({grid})" if mode == BatteryMode.BOOST_CHARGING else ""
            )
            out["events"].append(f"{now:%H:%M} {label} [{data.debug_mode_source}]")
            prev_mode = mode

        # --- Powerwall, one minute ---
        s, ld = solar[i], load[i]
        surplus = s - ld
        if soc >= hold_soc and (release_min is None or i < release_min):
            hold_on = True
        elif release_min is not None and i >= release_min:
            hold_on = False
        if mode == BatteryMode.BOOST_CHARGING and not data.boost_solar_only:
            charge_kw = cfg.boost_charge_rate_kw
        elif mode == BatteryMode.GRID_CHARGING:
            charge_kw = cfg.charge_rate_kw
        elif mode == BatteryMode.BOOST_CHARGING and ignore_nudge and hold_on:
            charge_kw = 0.0  # Tesla keeps holding through the solar-only boost
        elif mode == BatteryMode.BOOST_CHARGING:
            charge_kw = min(max(surplus, 0.0), cfg.boost_charge_rate_kw)
        elif hold_on:
            charge_kw = 0.0
        else:
            charge_kw = min(max(surplus, 0.0), cfg.solar_charge_rate_kw)
        if soc >= 100.0:
            charge_kw = 0.0
        stored = _tapered_stored_kwh(soc, charge_kw, 1 / 60, cfg) if charge_kw else 0.0
        drawn_kw = stored * 60.0 / cfg.charge_efficiency if charge_kw else 0.0
        discharge_kw = 0.0
        if mode == BatteryMode.SELF_CONSUMPTION and surplus < 0 and soc > 10.0:
            discharge_kw = min(-surplus, cfg.discharge_rate_kw)
        soc = min(100.0, soc + stored / cfg.battery_capacity_kwh * 100.0)
        soc -= (
            discharge_kw
            / 60.0
            / cfg.discharge_efficiency
            / cfg.battery_capacity_kwh
            * 100.0
        )
        battery_kw = -drawn_kw + discharge_kw
        grid_kw = ld + drawn_kw - discharge_kw - s
        if grid_kw > 0:
            out["import_kwh_total"] += grid_kw / 60.0
            if drawn_kw > 0:
                out["import_kwh_while_charging"] += min(grid_kw, drawn_kw) / 60.0
        if mode in (BatteryMode.BOOST_CHARGING, BatteryMode.GRID_CHARGING) and not (
            mode == BatteryMode.BOOST_CHARGING and data.boost_solar_only
        ):
            out["grid_charge_minutes"] += 1
            if out["grid_on_at"] is None:
                out["grid_on_at"] = now.strftime("%H:%M")
        if soc >= target and out["reached_target_at"] is None:
            out["reached_target_at"] = now.strftime("%H:%M")
    out["soc_at_dw"] = round(soc, 1)
    out["import_kwh_while_charging"] = round(out["import_kwh_while_charging"], 3)
    out["import_kwh_total"] = round(out["import_kwh_total"], 3)
    return out


class _NeverHeld(TeslaHoldDetector):
    def update(self, *args: Any, **kwargs: Any) -> bool:
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--history", type=Path, required=True)
    ap.add_argument("--day", action="append", dest="days")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--hold-soc", type=float, default=78.0)
    ap.add_argument("--hold-release", default="13:30", help="HH:MM or 'never'")
    ap.add_argument("--target", type=float, default=100.0)
    ap.add_argument("--margin", type=float, default=15.0)
    ap.add_argument("--plan-charge-from", default=None, help="HH:MM")
    ap.add_argument(
        "--forecast-accuracy",
        type=float,
        default=1.0,
        help="solar_forecast_accuracy the planner trusts (actual solar is unchanged)",
    )
    ap.add_argument(
        "--ignore-nudge",
        action="store_true",
        help="Tesla keeps holding through a solar-only boost (SOC stays flat)",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    days = args.days or ["2026-12-08", "2026-12-09", "2026-12-10"]
    if args.fetch:
        fetch(args.history, days)
    report = {}
    for day in days:
        history = json.loads((args.history / f"{day}.json").read_text())
        report[day] = {
            arm: replay(
                history,
                day,
                arm,
                args.hold_soc,
                args.hold_release,
                args.target,
                args.margin,
                args.plan_charge_from,
                args.forecast_accuracy,
                args.ignore_nudge,
            )
            for arm in ("before", "after")
        }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    for day, arms in report.items():
        print(f"== {day}")
        for arm, r in arms.items():
            print(
                f"  {arm:6} import while charging {r['import_kwh_while_charging']:.3f} kWh"
                f" | grid-charge min {r['grid_charge_minutes']:3d}"
                f" | hold seen {r['hold_recognised_at']} nudge {r['nudge_at']}"
                f" | grid on {r['grid_on_at']}"
                f" | target at {r['reached_target_at']} | SOC@15:00 {r['soc_at_dw']}"
            )
            for e in r["events"]:
                print(f"           {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
