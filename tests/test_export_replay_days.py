"""The replay exporter gives every real-day capture a tomorrow (#1302)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from scripts import export_replay_days as erd

AEDT = timezone(timedelta(hours=11))


def _series(day: str, kw: float) -> list[dict]:
    start = datetime.fromisoformat(f"{day}T00:00:00+11:00")
    return [
        {
            "period_start": (start + timedelta(minutes=30 * i)).isoformat(),
            "pv_estimate": kw if 14 <= i <= 30 else 0.0,
            "pv_estimate10": kw if 14 <= i <= 30 else 0.0,
            "pv_estimate90": kw if 14 <= i <= 30 else 0.0,
        }
        for i in range(48)
    ]


def _capture(
    path, day: str, kw: float, *, tomorrow=None, source="measured", compact=False
):
    doc = {
        "name": f"replay-{day}",
        "input": {
            "test_time": f"{day}T15:05:40+11:00",
            "solar_source": source,
            "solcast_today": _series(day, kw),
            "solcast_tomorrow": tomorrow or [],
        },
    }
    path.write_text(
        json.dumps(doc, separators=(",", ":"))
        if compact
        else json.dumps(doc, indent=2) + "\n"
    )
    return path


def test_tomorrow_is_the_next_days_measured_series_when_it_exists():
    today, tomorrow = _series("2026-10-06", 2.0), _series("2026-10-07", 5.0)
    series, source = erd.tomorrow_for(today, tomorrow)
    assert (series, source) == (tomorrow, erd.TOMORROW_MEASURED)


def test_a_next_day_with_no_sun_in_it_is_not_data():
    series, source = erd.tomorrow_for(
        _series("2026-10-06", 2.0), _series("2026-10-07", 0.0)
    )
    assert source == erd.TOMORROW_SHIFTED


def test_without_a_next_day_today_is_moved_forward_24_hours_and_says_so():
    today = _series("2026-10-06", 2.0)
    series, source = erd.tomorrow_for(today, None)
    assert source == erd.TOMORROW_SHIFTED
    assert [s["pv_estimate"] for s in series] == [s["pv_estimate"] for s in today]
    assert series[0]["period_start"] == "2026-10-07T00:00:00+11:00"
    assert today[0]["period_start"] == "2026-10-06T00:00:00+11:00"


def test_backfill_uses_the_neighbouring_capture_and_falls_back_on_the_last_day(
    tmp_path,
):
    a = _capture(tmp_path / "a.json", "2026-10-06", 2.0)
    b = _capture(tmp_path / "b.json", "2026-10-07", 5.0, compact=True)
    counts = erd.backfill_tomorrow([a, b])
    assert counts[erd.TOMORROW_MEASURED] == 1
    assert counts[erd.TOMORROW_SHIFTED] == 1
    first = json.loads(a.read_text())["input"]
    assert first["solar_tomorrow_source"] == erd.TOMORROW_MEASURED
    assert first["solcast_tomorrow"][16]["pv_estimate"] == 5.0
    last = json.loads(b.read_text())["input"]
    assert last["solar_tomorrow_source"] == erd.TOMORROW_SHIFTED
    assert last["solcast_tomorrow"][0]["period_start"] == "2026-10-08T00:00:00+11:00"


def test_backfill_keeps_each_files_layout_so_the_diff_shows_only_the_change(tmp_path):
    indented = _capture(tmp_path / "a.json", "2026-10-06", 2.0)
    compact = _capture(tmp_path / "b.json", "2026-10-07", 5.0, compact=True)
    erd.backfill_tomorrow([indented, compact])
    assert indented.read_text().startswith('{\n  "name"')
    assert "\n" not in compact.read_text()


def test_backfill_leaves_hand_written_and_already_filled_captures_alone(tmp_path):
    hand = _capture(tmp_path / "h.json", "2026-10-06", 2.0, source=None)
    filled = _capture(
        tmp_path / "f.json", "2026-10-07", 5.0, tomorrow=_series("2026-10-08", 1.0)
    )
    before = (hand.read_text(), filled.read_text())
    counts = erd.backfill_tomorrow([hand, filled])
    assert counts["left"] == 2
    assert (hand.read_text(), filled.read_text()) == before
