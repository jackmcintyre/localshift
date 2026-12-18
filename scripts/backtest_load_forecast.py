#!/usr/bin/env python3
"""backtest_load_forecast.py - does the load profile track recorded load? (#1331)

For each day D it rebuilds the hour-of-day load profile from the 28 days before
D, using the real ``HistoryFetcher._compute_historical_profiles`` and
``LoadForecaster.estimate_hourly_consumption_kw`` (no live blend, no weather
term), sums the 24 hourly kW values and compares that with the measured daily
kWh. It runs the current code ("new") and, with the recency weighting patched
out, the old equal-weight profile ("baseline").

Input is Home Assistant REST history for the load power sensor (kW), one or
more JSON files from ``/api/history/period/...?filter_entity_id=...``. Keep
those files outside the repo: they are house data.

  scripts/backtest_load_forecast.py hist1.json hist2.json \
      --hot 2026-12-11 2026-12-18 --mild 2026-11-08 2026-12-18

Exit status is 1 if the hot-stretch ratio leaves --hot-range (default
0.90-1.10) or the mild-stretch ratio is worse than baseline by more than
--mild-slack points (default 2).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.localshift.const import (  # noqa: E402
    CONF_LOAD_HALF_LIFE_DAYS,
    HISTORY_WINDOW_DAYS,
)
from custom_components.localshift.forecast.history import HistoryFetcher  # noqa: E402
from custom_components.localshift.forecast.load import (  # noqa: E402
    LoadForecaster,
    LoadProfiles,
)


def hourly_means(files: list[str], tz: ZoneInfo) -> dict[datetime, float]:
    """Time-weighted hourly mean kW from raw state-change history."""
    points: list[tuple[datetime, float]] = []
    for name in files:
        for series in json.loads(Path(name).read_text()):
            for row in series:
                try:
                    kw = float(row["state"])
                except (KeyError, TypeError, ValueError):
                    continue
                stamp = row.get("last_changed") or row.get("last_updated")
                if stamp:
                    points.append((datetime.fromisoformat(stamp).astimezone(tz), kw))
    points.sort()
    total: dict[datetime, float] = defaultdict(float)
    secs: dict[datetime, float] = defaultdict(float)
    for (t0, kw), (t1, _) in zip(points, points[1:], strict=False):
        t = t0
        while t < t1:
            hour = t.replace(minute=0, second=0, microsecond=0)
            seg_end = min(hour + timedelta(hours=1), t1)
            seg = (seg_end - t).total_seconds()
            total[hour] += kw * seg
            secs[hour] += seg
            t = seg_end
    return {h: total[h] / secs[h] for h in total if secs[h] >= 1800}


def forecast_day(
    day: date,
    hourly: dict[datetime, float],
    tz: ZoneInfo,
    half_life: float | None = None,
) -> float | None:
    """Sum of the 24 forecast hours for ``day`` from the preceding window."""
    midnight = datetime.combine(day, time(0), tz)
    start = midnight - timedelta(days=HISTORY_WINDOW_DAYS)
    rows = [
        {"start": h.astimezone(ZoneInfo("UTC")), "mean": kw}
        for h, kw in sorted(hourly.items())
        if start <= h < midnight
    ]
    if not rows:
        return None
    entry = MagicMock()
    entry.options = {} if half_life is None else {CONF_LOAD_HALF_LIFE_DAYS: half_life}
    hass = MagicMock()
    hass.config.time_zone = str(tz)
    result = HistoryFetcher(hass, entry)._compute_historical_profiles(rows, tz)
    forecaster = LoadForecaster(entry)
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
    return sum(
        forecaster.estimate_hourly_consumption_kw(
            result["combined_avg"], hour, None, 0.0, day_of_week=day.weekday()
        )[0]
        for hour in range(24)
    )


def evaluate(
    days: list[date],
    hourly: dict[datetime, float],
    tz: ZoneInfo,
    verbose: bool,
    half_life: float | None = None,
) -> tuple[float, float, int]:
    """Return (forecast/actual ratio, mean abs daily error %, days used)."""
    actual_total = forecast_total = 0.0
    errors: list[float] = []
    for day in days:
        hours = [hourly.get(datetime.combine(day, time(h), tz)) for h in range(24)]
        if None in hours:
            continue
        actual = sum(hours)  # type: ignore[arg-type]
        forecast = forecast_day(day, hourly, tz, half_life)
        if forecast is None:
            continue
        actual_total += actual
        forecast_total += forecast
        errors.append(abs(forecast - actual) / actual)
        if verbose:
            print(f"  {day} {actual:6.1f} {forecast:6.1f} {forecast / actual:5.2f}")
    if not errors:
        return 0.0, 0.0, 0
    return forecast_total / actual_total, 100 * sum(errors) / len(errors), len(errors)


def span(a: str, b: str) -> list[date]:
    start, end = date.fromisoformat(a), date.fromisoformat(b)
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("history", nargs="+", help="HA history JSON file(s)")
    ap.add_argument("--tz", default="Australia/Sydney")
    ap.add_argument("--hot", nargs=2, metavar=("FROM", "TO"), required=True)
    ap.add_argument("--mild", nargs=2, metavar=("FROM", "TO"), required=True)
    ap.add_argument("--hot-range", nargs=2, type=float, default=[0.90, 1.10])
    ap.add_argument("--mild-slack", type=float, default=2.0, help="points")
    ap.add_argument("--half-life", type=float, help="days (default: shipped value)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    tz = ZoneInfo(args.tz)
    hourly = hourly_means(args.history, tz)
    stretches = {"hot": span(*args.hot), "mild": span(*args.mild)}
    ratios: dict[str, dict[str, float]] = {}
    for label in ("baseline", "new"):
        if label == "baseline":
            # Old behaviour: equal weights, bucket counts over the whole window.
            patch = HistoryFetcher._apply_recency
            HistoryFetcher._apply_recency = lambda self, rows, *a: a  # type: ignore[assignment]
        ratios[label] = {}
        for name, days in stretches.items():
            if args.verbose:
                print(f"{label} {name}: day actual forecast ratio")
            ratio, mape, used = evaluate(days, hourly, tz, args.verbose, args.half_life)
            ratios[label][name] = ratio
            print(
                f"{label:9s} {name:5s} ratio {ratio:.2f}  MAPE {mape:4.0f}%  ({used} days)"
            )
        if label == "baseline":
            HistoryFetcher._apply_recency = patch  # type: ignore[assignment]

    lo, hi = args.hot_range
    ok_hot = lo <= ratios["new"]["hot"] <= hi
    # Ratios closer to 1.0 are better; "worse" means farther from 1.0.
    drift = abs(ratios["new"]["mild"] - 1) - abs(ratios["baseline"]["mild"] - 1)
    ok_mild = drift * 100 <= args.mild_slack
    print(
        f"hot in {lo:.2f}-{hi:.2f}: {'PASS' if ok_hot else 'FAIL'}; "
        f"mild vs baseline {drift * 100:+.1f} pts (limit {args.mild_slack:g}): "
        f"{'PASS' if ok_mild else 'FAIL'}"
    )
    return 0 if ok_hot and ok_mild else 1


if __name__ == "__main__":
    sys.exit(main())
