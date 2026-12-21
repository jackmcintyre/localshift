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


# --- the live export path (build_day) -------------------------------------

DECISION = datetime.fromisoformat("2026-10-06T15:00:00+11:00")
DAY_START = datetime.fromisoformat("2026-10-06T00:00:00+11:00")
DAY_END = DAY_START + timedelta(days=1)


def _fake_history(calls):
    """Home Assistant stand-in: today's sun is 3 kW, the next day's is 6 kW."""

    def sample(when, value):
        return {"last_updated": when.isoformat(), "state": str(value)}

    def fake(url, token, entities, start, end):
        calls.append((tuple(entities), start))
        if entities == [erd.SOLAR_POWER]:
            sun = 6.0 if start >= DAY_END else 3.0
            return {erd.SOLAR_POWER: [sample(start + timedelta(hours=10), sun)]}
        at = DECISION - timedelta(minutes=5)
        forecast = [
            {"time": (DECISION + timedelta(minutes=30 * i)).isoformat(), "value": 0.2}
            for i in range(4)
        ]
        out = {
            entity: [sample(at, 50.0)]
            for entity in (*erd.SCALARS.values(), erd.SOLCAST_TODAY)
        }
        for entity in (erd.PRICE_GENERAL, erd.PRICE_FEED_IN):
            out[entity] = [{**sample(at, 0.2), "attributes": {"forecast": forecast}}]
        return out

    return fake


def _build(monkeypatch, now):
    calls: list = []
    monkeypatch.setattr(erd, "history", _fake_history(calls))
    scenario = erd.build_day("u", "t", DECISION, now=now)
    return scenario["input"], calls


def test_a_finished_next_day_is_filed_under_its_own_midnight(monkeypatch):
    inp, _ = _build(monkeypatch, DAY_END + timedelta(days=2))
    assert inp["solar_tomorrow_source"] == erd.TOMORROW_MEASURED
    tomorrow = inp["solcast_tomorrow"]
    assert tomorrow[0]["period_start"] == DAY_END.isoformat()
    # the 6 kW reading lands in the 10:00 bucket of the next day, not today's
    assert tomorrow[20]["pv_estimate"] == 6.0
    assert {s["pv_estimate"] for s in inp["solcast_today"]} == {0.0, 3.0}


def test_a_next_day_still_in_progress_is_not_used(monkeypatch):
    inp, calls = _build(monkeypatch, DAY_END + timedelta(hours=12))
    assert inp["solar_tomorrow_source"] == erd.TOMORROW_SHIFTED
    assert all(
        start < DAY_END for entities, start in calls if entities == (erd.SOLAR_POWER,)
    )
    assert inp["solcast_tomorrow"][20]["pv_estimate"] == 3.0
