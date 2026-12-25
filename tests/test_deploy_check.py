"""Unit tests for scripts/deploy_check.py.

Each invariant is exercised both ways: the healthy pair of dumps passes, and
breaking exactly one thing fails exactly that check.
"""

import copy
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import deploy_check as dc

NOW = datetime(2026, 10, 14, 10, 20, 30)


def _set_counts(ents, healthy: int, total: int) -> None:
    """Set the health sensor to healthy/total with matching required entries."""
    ents[dc.HEALTH]["state"] = f"{healthy}/{total}"
    ents[dc.HEALTH]["attributes"] = {
        "entities": {},
        "localshift_entities": {
            f"k{i}": {
                "entity_id": f"sensor.k{i}",
                "status": "ok" if i < healthy else "unavailable",
                "category": "required",
            }
            for i in range(total)
        },
    }


def _dump() -> dict[str, dict]:
    ents = _dump_without_entries()
    _set_counts(ents, 68, 68)
    return ents


def _dump_without_entries() -> dict[str, dict]:
    def ent(state, **attrs):
        return {"state": state, "attributes": attrs}

    return {
        dc.HEALTH: ent("68/68"),
        dc.SUMMARY: ent(
            "success",
            config_options={"battery_target": 95.0, "minimum_target_soc": 10.0},
            initial_soc_pct=17.2,
            dw_entry_soc_pct=98.9,
            cycle_id="abc",
        ),
        dc.PLAN: ent("computed", total_slots=59, decisions=[]),
        dc.AUTOMATION: ent("on"),
        dc.DRY_RUN: ent("off"),
        dc.MODE: ent("optimizer"),
        dc.POWERWALL_SOC: ent("17.0"),
        "sensor.localshift_net_cost": ent("1.2"),
    }


def _log() -> list[str]:
    ls = "[custom_components.localshift.engine.optimizer_facade]"
    return [
        "2026-10-14 10:08:02.796 WARNING (SyncWorker_0) [homeassistant.loader] custom integration hacs",
        f"2026-10-14 10:08:16.129 WARNING (MainThread) {ls} Cannot read Tesla tariff from calendar",
        f"2026-10-14 10:08:16.202 WARNING (MainThread) {ls} DP optimizer: invalid SOC non_positive, skipping",
        f"2026-10-14 10:08:16.349 WARNING (MainThread) {ls} DP optimizer: invalid SOC non_positive, skipping",
        f"2026-10-14 10:18:15.000 INFO (MainThread) {ls} Pre-charge decision: initial_soc=17.2%",
        f"2026-10-14 10:19:15.000 INFO (MainThread) {ls} Pre-charge decision: initial_soc=17.2%",
        f"2026-10-14 10:20:15.000 INFO (MainThread) {ls} Pre-charge decision: initial_soc=17.2%",
    ]


def _failed(checks) -> list[str]:
    return [c.name for c in checks if not c.ok]


def _run(before=None, after=None, log=None, **kwargs):
    return dc.run_checks(
        before or _dump(), after or _dump(), log or _log(), NOW, **kwargs
    )


def test_healthy_pair_passes():
    assert _failed(_run()) == []


def test_lost_entity_fails_unless_allowed():
    after = _dump()
    del after["sensor.localshift_net_cost"]
    assert _failed(_run(after=after)) == ["entities present"]
    assert (
        _failed(
            _run(after=after, allow_removed_entities={"sensor.localshift_net_cost"})
        )
        == []
    )


def test_newly_unavailable_entity_fails():
    after = _dump()
    after["sensor.localshift_net_cost"]["state"] = "unavailable"
    assert _failed(_run(after=after)) == ["none newly unavailable"]


def test_already_unavailable_entity_is_not_new():
    before, after = _dump(), _dump()
    before["sensor.localshift_net_cost"]["state"] = "unavailable"
    after["sensor.localshift_net_cost"]["state"] = "unavailable"
    assert _failed(_run(before=before, after=after)) == []


def test_health_drop_fails():
    after = _dump()
    _set_counts(after, 67, 68)
    assert _failed(_run(after=after)) == ["entity health"]


def test_deliberate_removal_needs_all_healthy():
    after = _dump()
    del after["sensor.localshift_net_cost"]
    allowed = {"sensor.localshift_net_cost"}
    _set_counts(after, 67, 67)
    assert _failed(_run(after=after, allow_removed_entities=allowed)) == []
    _set_counts(after, 66, 67)
    assert _failed(_run(after=after, allow_removed_entities=allowed)) == [
        "entity health"
    ]


def test_lost_summary_attribute_fails_unless_allowed():
    after = _dump()
    del after[dc.SUMMARY]["attributes"]["cycle_id"]
    assert _failed(_run(after=after)) == [
        "attributes kept: localshift_optimizer_summary"
    ]
    assert _failed(_run(after=after, allow_removed_attrs={"cycle_id"})) == []


def test_a_report_that_cleared_is_not_a_lost_attribute():
    """#1277: the summary carries it only while the battery is not following."""
    before = _dump()
    before[dc.SUMMARY]["attributes"]["battery_not_following"] = "storm_watch"
    assert _failed(_run(before=before)) == []


def test_lost_plan_attribute_fails():
    after = _dump()
    del after[dc.PLAN]["attributes"]["decisions"]
    assert _failed(_run(after=after)) == [
        "attributes kept: localshift_optimizer_plan_detailed"
    ]


def test_changed_config_option_fails():
    after = _dump()
    after[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 80.0
    checks = _run(after=after)
    assert _failed(checks) == ["config_options identical"]
    assert "battery_target 95.0->80.0" in next(c.detail for c in checks if not c.ok)


# --- intended changes (#1241) -------------------------------------------------
# e4c166f shipped #1210, which dropped two validated Amber keys (health 70/70 ->
# 68/68) and corrected the pricing_source readout ('amber' -> 'amber_express').
# Both were intended, and the check failed both.


def _detail(checks, name: str) -> str:
    return next(c.detail for c in checks if c.name == name)


def _e4c166f_pair():
    before, after = _dump(), _dump()
    _set_counts(before, 70, 70)
    _set_counts(after, 68, 68)
    before[dc.SUMMARY]["attributes"]["config_options"]["pricing_source"] = "amber"
    after[dc.SUMMARY]["attributes"]["config_options"]["pricing_source"] = (
        "amber_express"
    )
    return before, after


PRICING_DECLARED = {"pricing_source": ("amber", "amber_express")}


def test_health_total_change_passes_when_fully_healthy():
    before, after = _e4c166f_pair()
    checks = _run(before=before, after=after, expected_config=PRICING_DECLARED)
    assert _failed(checks) == []
    assert _detail(checks, "entity health") == "70/70 -> 68/68"


@pytest.mark.parametrize("health", ["67/68", "0/68", "0/0", "68", "x/y"])
def test_health_not_fully_healthy_fails(health):
    before, after = _e4c166f_pair()
    after[dc.HEALTH]["state"] = health
    checks = _run(before=before, after=after, expected_config=PRICING_DECLARED)
    assert _failed(checks) == ["entity health"]


def test_health_0_of_0_after_is_still_not_settled():
    before, after = _e4c166f_pair()
    after[dc.HEALTH]["state"] = "0/0"
    assert "no health tick" in dc.not_settled(before, after)


# --- optional entities (#1300) -------------------------------------------------
# An optional dependency (weather, say) can be down for days. A ship cannot change
# that, so it must not fail the check; only an entity that got worse can.


def _with_entries(ents, entries: dict[str, tuple[str, str]]):
    """Health sensor from {key: (status, category)}, state counting the ok ones."""
    ents[dc.HEALTH]["state"] = (
        f"{sum(s == 'ok' for s, _ in entries.values())}/{len(entries)}"
    )
    ents[dc.HEALTH]["attributes"] = {
        "entities": {
            k: {"entity_id": f"sensor.{k}", "status": s, "category": c}
            for k, (s, c) in entries.items()
        },
        "localshift_entities": {},
    }
    return ents


REQ_OK = {"net_cost": ("ok", "required"), "soc": ("ok", "required")}


def test_optional_down_before_and_after_passes_and_is_reported():
    entries = {**REQ_OK, "weather": ("unavailable", "optional")}
    before = _with_entries(_dump(), entries)
    after = _with_entries(_dump(), entries)
    assert dc.not_settled(before, after) is None
    checks = _run(before=before, after=after)
    assert _failed(checks) == []
    assert _detail(checks, "entity health") == (
        "2/3 -> 2/3; optional, already down before: sensor.weather (unavailable)"
    )


def test_optional_that_newly_breaks_fails():
    before = _with_entries(_dump(), {**REQ_OK, "weather": ("ok", "optional")})
    after = _with_entries(_dump(), {**REQ_OK, "weather": ("unavailable", "optional")})
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["entity health"]
    assert "unhealthy: sensor.weather (unavailable)" in _detail(checks, "entity health")


def test_optional_down_after_but_absent_before_fails():
    before = _with_entries(_dump(), REQ_OK)
    after = _with_entries(_dump(), {**REQ_OK, "weather": ("unavailable", "optional")})
    assert _failed(_run(before=before, after=after)) == ["entity health"]


def test_required_unhealthy_fails_even_when_it_was_down_before():
    entries = {**REQ_OK, "soc": ("unavailable", "required")}
    before = _with_entries(_dump(), entries)
    after = _with_entries(_dump(), entries)
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["entity health"]
    assert "unhealthy: sensor.soc (unavailable)" in _detail(checks, "entity health")


def test_required_down_beside_an_already_down_optional_still_fails():
    before = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", "optional")})
    after = _with_entries(
        _dump(),
        {
            "net_cost": ("ok", "required"),
            "soc": ("unavailable", "required"),
            "w": ("unavailable", "optional"),
        },
    )
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["entity health"]
    detail = _detail(checks, "entity health")
    assert (
        "unhealthy: sensor.soc" in detail and "already down before: sensor.w" in detail
    )


def test_missing_health_attribute_fails():
    after = _dump()
    del after[dc.HEALTH]["attributes"]
    checks = _run(after=after)
    assert _failed(checks) == ["entity health"]
    assert "missing or unreadable" in _detail(checks, "entity health")


def test_empty_health_entries_fail():
    after = _with_entries(_dump(), {})
    after[dc.HEALTH]["state"] = "68/68"
    assert _failed(_run(after=after)) == ["entity health"]


def test_count_that_disagrees_with_the_entries_fails():
    # The state claims one entity is down but every entry reads ok (or the
    # reverse): garbled data is not a pass.
    after = _dump()
    after[dc.HEALTH]["state"] = "60/68"
    checks = _run(after=after)
    assert _failed(checks) == ["entity health"]
    assert "disagrees" in _detail(checks, "entity health")


def test_entry_without_a_category_counts_as_required():
    entries = {**REQ_OK, "weather": ("unavailable", "optional")}
    before = _with_entries(_dump(), entries)
    after = _with_entries(_dump(), entries)
    del after[dc.HEALTH]["attributes"]["entities"]["weather"]["category"]
    assert _failed(_run(before=before, after=after)) == ["entity health"]


def test_unknown_since_restart_is_still_not_settled_beside_a_down_optional():
    # B1: the dead optional is left out, so a required entry still "unknown"
    # after the first tick waits (exit 3) instead of failing (exit 1).
    before = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", "optional")})
    after = _with_entries(
        _dump(),
        {
            "net_cost": ("ok", "required"),
            "soc": ("unknown", "required"),
            "w": ("unavailable", "optional"),
        },
    )
    assert "sensor.soc" in dc.not_settled(before, after)
    assert "sensor.w" not in dc.not_settled(before, after)
    # Without the unknown entry the dead optional alone is settled, not waited on.
    settled = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", "optional")})
    assert dc.not_settled(before, settled) is None


def test_down_optional_does_not_hide_a_real_required_failure():
    before = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", "optional")})
    after = _with_entries(
        _dump(),
        {
            "net_cost": ("ok", "required"),
            "soc": ("unavailable", "required"),
            "w": ("unavailable", "optional"),
        },
    )
    assert dc.not_settled(before, after) is None  # judged, and fails


def test_new_optional_entry_with_no_status_fails():
    # None == None must not excuse an entry that was never in the before dump.
    before = _with_entries(_dump(), REQ_OK)
    after = _with_entries(_dump(), {**REQ_OK, "x": ("ok", "optional")})
    del after[dc.HEALTH]["attributes"]["entities"]["x"]["status"]
    after[dc.HEALTH]["state"] = "2/3"
    assert _failed(_run(before=before, after=after)) == ["entity health"]


def test_optional_with_no_status_in_both_dumps_fails():
    entries = {**REQ_OK, "x": ("ok", "optional")}
    before, after = (_with_entries(_dump(), entries) for _ in range(2))
    for ents in (before, after):
        del ents[dc.HEALTH]["attributes"]["entities"]["x"]["status"]
        ents[dc.HEALTH]["state"] = "2/3"
    assert _failed(_run(before=before, after=after)) == ["entity health"]


@pytest.mark.parametrize(
    ("was", "now"),
    [
        (("unavailable", "optional"), ("unavailable", "required")),
        (("unavailable", "required"), ("unavailable", "optional")),
        (("stale", "optional"), ("missing", "optional")),
    ],
)
def test_changed_optional_does_not_hold_a_real_failure_at_not_settled(was, now):
    # soc is a real failure (unavailable, was ok); the weather entity moved, so it
    # is not excused and the dump is judged (exit 1), not parked at exit 3.
    before = _with_entries(_dump(), {**REQ_OK, "w": was})
    after = _with_entries(
        _dump(),
        {"net_cost": ("ok", "required"), "soc": ("unknown", "required"), "w": now},
    )
    assert dc.not_settled(before, after) is None
    assert _failed(_run(before=before, after=after)) == ["entity health"]


def test_unknown_optional_that_was_ok_before_is_not_settled():
    before = _with_entries(_dump(), {**REQ_OK, "w": ("ok", "optional")})
    after = _with_entries(_dump(), {**REQ_OK, "w": ("unknown", "optional")})
    assert "sensor.w" in dc.not_settled(before, after)


@pytest.mark.parametrize(
    ("was", "now"),
    [("optional", "required"), ("required", "optional")],
)
def test_category_move_while_down_fails(was, now):
    # Both dumps must call it optional before it is excused; a move either way is
    # judged strictly (an optional turning required is a real change).
    before = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", was)})
    after = _with_entries(_dump(), {**REQ_OK, "w": ("unavailable", now)})
    assert _failed(_run(before=before, after=after)) == ["entity health"]


def test_optional_status_change_while_down_fails():
    before = _with_entries(_dump(), {**REQ_OK, "w": ("stale", "optional")})
    after = _with_entries(_dump(), {**REQ_OK, "w": ("missing", "optional")})
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["entity health"]
    assert "unhealthy: sensor.w (missing)" in _detail(checks, "entity health")


def test_validated_entry_that_disappears_is_not_failed_by_design():
    # #1241: a ship may stop validating a key on purpose (e4c166f dropped two).
    before = _with_entries(_dump(), REQ_OK)
    after = _with_entries(_dump(), {"net_cost": ("ok", "required")})
    assert _failed(_run(before=before, after=after)) == []


def test_declared_config_change_passes():
    before, after = _e4c166f_pair()
    checks = _run(before=before, after=after, expected_config=PRICING_DECLARED)
    assert _failed(checks) == []
    assert _detail(checks, "config_options identical") == (
        "expected: pricing_source 'amber'->'amber_express'"
    )


def test_undeclared_config_change_still_fails():
    before, after = _e4c166f_pair()
    assert _failed(_run(before=before, after=after)) == ["config_options identical"]
    # A declaration for one key does not cover another.
    after[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 80.0
    checks = _run(before=before, after=after, expected_config=PRICING_DECLARED)
    assert _failed(checks) == ["config_options identical"]
    assert _detail(checks, "config_options identical") == (
        "changed: battery_target 95.0->80.0; "
        "expected: pricing_source 'amber'->'amber_express'"
    )


@pytest.mark.parametrize(
    "declared",
    [
        ("amber", "localvolts"),  # lands on a different value
        ("localvolts", "amber_express"),  # starts from a different value
    ],
)
def test_mismatched_declared_change_fails(declared):
    before, after = _e4c166f_pair()
    checks = _run(
        before=before, after=after, expected_config={"pricing_source": declared}
    )
    assert _failed(checks) == ["config_options identical"]
    detail = _detail(checks, "config_options identical")
    assert detail.startswith("changed: pricing_source 'amber'->'amber_express'")
    assert f"declared {declared[0]!r}->{declared[1]!r}" in detail


def test_declared_change_that_did_not_happen_passes():
    # Declared but not seen (e.g. the readout was already corrected): nothing
    # changed, so the check stays "identical".
    checks = _run(expected_config=PRICING_DECLARED)
    assert _failed(checks) == []
    assert _detail(checks, "config_options identical") == "identical"


def test_allowed_config_change_passes_whatever_the_values():
    before, after = _e4c166f_pair()
    checks = _run(
        before=before, after=after, allow_config_changes=frozenset({"pricing_source"})
    )
    assert _failed(checks) == []
    assert _detail(checks, "config_options identical") == (
        "allowed: pricing_source 'amber'->'amber_express'"
    )


def _write_expected(tmp_path, payload) -> "os.PathLike":
    path = tmp_path / "expected-changes.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return path


def test_load_expected_changes(tmp_path):
    assert dc.load_expected_changes(tmp_path / "missing.json") == {}
    path = _write_expected(
        tmp_path,
        {
            "_readme": "ignored",
            "expires": (dc.date.today() + timedelta(days=3)).isoformat(),
            "config_options": {
                "pricing_source": {"old": "amber", "new": "amber_express"},
                "battery_target": {"old": 95.0, "new": None},
            },
        },
    )
    assert dc.load_expected_changes(path) == {
        "pricing_source": ("amber", "amber_express"),
        "battery_target": (95.0, None),
    }
    assert dc.load_expected_changes(_write_expected(tmp_path, {})) == {}


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        {"config_options": []},
        {"config_options": {"pricing_source": "amber_express"}},
        {"config_options": {"pricing_source": {"new": "amber_express"}}},
    ],
)
def test_malformed_expected_changes_is_refused(tmp_path, payload):
    with pytest.raises(ValueError, match="expected-changes"):
        dc.load_expected_changes(_write_expected(tmp_path, payload))


def test_repo_expected_changes_file_is_valid():
    # The file ships inside the integration (#1301) and must always parse.
    path = dc.expected_changes_path()
    assert path.is_file()
    assert path.parent.name == "localshift"
    assert path.parent.parent.name == "custom_components"
    dc.load_expected_changes(path)


@pytest.mark.parametrize(
    ("entity", "state", "check"),
    [
        (dc.AUTOMATION, "off", "automation enabled"),
        (dc.DRY_RUN, "on", "dry run off"),
        (dc.MODE, "manual", "optimization mode unchanged"),
        (dc.SUMMARY, "failed", "summary state success"),
    ],
)
def test_switch_and_state_regressions_fail(entity, state, check):
    after = _dump()
    after[entity]["state"] = state
    assert _failed(_run(after=after)) == [check]


def test_empty_plan_fails():
    after = _dump()
    after[dc.PLAN]["attributes"]["total_slots"] = 0
    assert _failed(_run(after=after)) == ["plan slot count"]


def test_slot_count_drift_within_tolerance_passes():
    after = _dump()
    after[dc.PLAN]["attributes"]["total_slots"] = 59 - dc.SLOT_COUNT_TOLERANCE
    assert _failed(_run(after=after)) == []
    after[dc.PLAN]["attributes"]["total_slots"] -= 1
    assert _failed(_run(after=after)) == ["plan slot count"]


def test_initial_soc_far_from_powerwall_fails():
    after = _dump()
    after[dc.POWERWALL_SOC]["state"] = "60"
    assert _failed(_run(after=after)) == ["initial SOC matches Powerwall"]


def test_missing_powerwall_reading_fails():
    after = _dump()
    del after[dc.POWERWALL_SOC]
    assert _failed(_run(after=after)) == ["initial SOC matches Powerwall"]


def test_dw_entry_move_fails_unless_allowed():
    after = _dump()
    after[dc.SUMMARY]["attributes"]["dw_entry_soc_pct"] = 80.0
    assert _failed(_run(after=after)) == ["projected DW entry"]
    assert _failed(_run(after=after, allow_dw_entry_move=True)) == []


def test_dw_entry_absent_on_both_sides_passes():
    before, after = _dump(), _dump()
    before[dc.SUMMARY]["attributes"]["dw_entry_soc_pct"] = None
    after[dc.SUMMARY]["attributes"]["dw_entry_soc_pct"] = None
    assert _failed(_run(before=before, after=after)) == []


def _set_dw(ents, soc, actual_at, target=95.0):
    attrs = ents[dc.SUMMARY]["attributes"]
    attrs["dw_entry_soc_pct"] = soc
    attrs["dw_entry_actual_at"] = actual_at
    attrs["dw_entry_actual_target_pct"] = target


def _projected_dw(checks) -> dc.Check:
    return next(c for c in checks if c.name == "projected DW entry")


def test_dw_entry_different_window_passes_as_informational():
    # 21 Oct: the before dump projected that afternoon's window (100.0); the
    # window happened, and the evening after dump projects the next day's.
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, 96.83, "2026-10-21T14:55:00+11:00")
    checks = _run(before=before, after=after)
    assert _failed(checks) == []
    assert "different window: before 100.0, after 96.83" in _projected_dw(checks).detail


def test_dw_entry_different_window_fails_when_after_under_target():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, 80.0, "2026-10-21T14:55:00+11:00", target=95.0)
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["projected DW entry"]
    detail = _projected_dw(checks).detail
    assert "different window" in detail
    assert "below target" in detail


def test_dw_entry_different_window_within_tolerance_of_target_passes():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, 92.0, "2026-10-21T14:55:00+11:00", target=95.0)
    assert _failed(_run(before=before, after=after)) == []


def test_dw_entry_different_window_without_projection_passes():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, None, "2026-10-21T14:55:00+11:00")
    assert _failed(_run(before=before, after=after)) == []


def test_dw_entry_different_window_without_target_passes():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, 50.0, "2026-10-21T14:55:00+11:00", target=None)
    assert _failed(_run(before=before, after=after)) == []


def test_dw_entry_same_window_drop_beyond_tolerance_still_fails():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-21T14:55:00+11:00")
    _set_dw(after, 80.0, "2026-10-21T14:55:00+11:00")
    checks = _run(before=before, after=after)
    assert _failed(checks) == ["projected DW entry"]
    assert "different window" not in _projected_dw(checks).detail


def test_dw_entry_different_window_ignored_when_move_allowed():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-20T14:55:00+11:00")
    _set_dw(after, 80.0, "2026-10-21T14:55:00+11:00")
    assert _failed(_run(before=before, after=after, allow_dw_entry_move=True)) == []


@pytest.mark.parametrize(
    ("before_at", "after_at"),
    [
        (None, "2026-10-21T14:55:00+11:00"),
        ("2026-10-20T14:55:00+11:00", None),
        ("not a time", "2026-10-21T14:55:00+11:00"),
        ("2026-10-20T14:55:00+11:00", "garbage"),
        ("2026-10-20T14:55:00", "2026-10-21T14:55:00+11:00"),
        (1234, "2026-10-21T14:55:00+11:00"),
    ],
)
def test_dw_entry_unusable_window_marker_keeps_old_behaviour(before_at, after_at):
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, before_at)
    _set_dw(after, 96.83, after_at)
    # 100.0 -> 96.83 is a 3.17 point drop: fails exactly as before this change.
    assert _failed(_run(before=before, after=after)) == ["projected DW entry"]


def test_dw_entry_after_marker_not_later_is_same_window():
    before, after = _dump(), _dump()
    _set_dw(before, 100.0, "2026-10-21T14:55:00+11:00")
    _set_dw(after, 96.83, "2026-10-21T03:55:00+00:00")  # same instant
    assert _failed(_run(before=before, after=after)) == ["projected DW entry"]


def test_error_line_fails():
    log = _log() + [
        "2026-10-14 10:20:20.000 ERROR (MainThread) [custom_components.localshift.coordinator] boom"
    ]
    assert _failed(_run(log=log)) == ["no localshift errors"]


def test_traceback_through_localshift_fails():
    log = _log() + [
        "2026-10-14 10:20:20.000 ERROR (MainThread) [homeassistant.core] Error doing job",
        "Traceback (most recent call last):",
        '  File "/config/custom_components/localshift/engine/x.py", line 3, in f',
        "ValueError: nope",
    ]
    assert _failed(_run(log=log)) == ["no localshift errors"]


def test_other_integration_error_is_ignored():
    log = _log() + [
        "2026-10-14 10:20:20.000 ERROR (MainThread) [custom_components.hacs] unrelated",
        "Traceback (most recent call last):",
        '  File "/config/custom_components/hacs/x.py", line 3, in f',
    ]
    assert _failed(_run(log=log)) == []


def test_unknown_warning_is_reported_but_does_not_fail():
    log = _log() + [
        "2026-10-14 10:20:20.000 WARNING (MainThread) [custom_components.localshift.state.machine] new thing"
    ]
    checks = _run(log=log)
    assert _failed(checks) == []
    assert "1 beyond" in next(c.detail for c in checks if "warnings" in c.name)


def test_benign_warning_repeated_late_is_reported():
    log = _log() + [
        "2026-10-14 10:20:20.000 WARNING (MainThread) [custom_components.localshift.engine.optimizer_facade] "
        "DP optimizer: invalid SOC non_positive, skipping"
    ]
    assert "1 beyond" in next(c.detail for c in _run(log=log) if "warnings" in c.name)


def test_too_few_plans_fails():
    assert _failed(_run(log=_log()[:5])) == ["planner running"]


def test_planner_gone_quiet_fails():
    checks = dc.run_checks(_dump(), _dump(), _log(), datetime(2026, 10, 14, 10, 30, 0))
    assert _failed(checks) == ["planner running"]


def test_unreadable_log_is_no_verdict_not_a_failure():
    with pytest.raises(dc.StartTimeUnknown, match="no timestamped lines"):
        _run(log=["no timestamps here"])


def test_main_unreadable_log_exits_2(tmp_path, capsys):
    dump = tmp_path / "d.json"
    dump.write_text(
        json.dumps({
            "meta": {},
            "groups": {"g": [{"entity_id": e, **v} for e, v in _dump().items()]},
        })
    )
    log = tmp_path / "ha.log"
    log.write_text("")
    code = dc.main(["--before", str(dump), "--after", str(dump), "--log", str(log)])
    assert code == 2
    assert "cannot tell" in capsys.readouterr().out


def _component(tmp_path, src_mtime, pyc_mtime):
    comp = tmp_path / "localshift"
    (comp / "__pycache__").mkdir(parents=True)
    src = comp / "sensor.py"
    src.write_text("x = 1\n")
    pyc = comp / "__pycache__" / "sensor.cpython-314.pyc"
    pyc.write_bytes(b"")
    os.utime(src, (src_mtime, src_mtime))
    os.utime(pyc, (pyc_mtime, pyc_mtime))
    return comp


RESTART = datetime(2026, 10, 14, 10, 8, 2)


def test_compiled_current_passes(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 100, RESTART.timestamp() + 10)
    assert dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_older_than_source_fails(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() + 50, RESTART.timestamp() + 10)
    assert not dc.check_compiled(comp, RESTART, expect_recompile=False).ok


def _stamp(comp, when, suffix="+00:00"):
    (comp / "BUILD").mkdir()
    iso = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    (comp / "BUILD" / "build.json").write_text(json.dumps({"build_time": iso + suffix}))


def test_compiled_before_copy_fails_only_when_recompile_expected(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 5000, RESTART.timestamp() - 4000)
    _stamp(comp, RESTART.timestamp() - 3000)
    assert dc.check_compiled(comp, RESTART, expect_recompile=False).ok
    assert not dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_after_two_later_restarts_passes(tmp_path):
    # ship, first restart compiles, two more restarts reuse the .pyc untouched
    shipped = RESTART.timestamp() - 12 * 86400
    comp = _component(tmp_path, shipped - 100, shipped + 30)
    _stamp(comp, shipped)
    assert dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_stale_still_fails_after_later_restart(tmp_path):
    shipped = RESTART.timestamp() - 12 * 86400
    comp = _component(tmp_path, shipped + 100, shipped + 30)
    _stamp(comp, shipped)
    assert not dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_z_suffixed_stamp_is_read(tmp_path):
    shipped = RESTART.timestamp() - 12 * 86400
    comp = _component(tmp_path, shipped - 1000, shipped - 500)
    _stamp(comp, shipped, "Z")
    assert not dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_malformed_stamp_passes_but_says_unchecked(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 5000, RESTART.timestamp() - 4000)
    (comp / "BUILD").mkdir()
    (comp / "BUILD" / "build.json").write_text("{not json")
    result = dc.check_compiled(comp, RESTART, expect_recompile=True)
    assert result.ok and "copy time unchecked" in result.detail


def test_compiled_no_stamp_says_unchecked(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 5000, RESTART.timestamp() - 4000)
    assert "copy time unchecked" in dc.check_compiled(comp, RESTART, True).detail


def test_compiled_future_stamp_fails(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 100, RESTART.timestamp() + 10)
    _stamp(comp, RESTART.timestamp() + 3600)
    assert not dc.check_compiled(comp, RESTART, expect_recompile=True).ok


def test_compiled_restart_before_copy_fails(tmp_path):
    comp = _component(tmp_path, RESTART.timestamp() - 100, RESTART.timestamp() + 500)
    _stamp(comp, RESTART.timestamp() + 300)
    result = dc.check_compiled(comp, RESTART, expect_recompile=True)
    assert not result.ok and "no restart since the copy" in result.detail


def test_compiled_without_stamp_relies_on_source_comparison(tmp_path):
    old = _component(
        tmp_path / "a", RESTART.timestamp() - 5000, RESTART.timestamp() - 4000
    )
    assert dc.check_compiled(old, RESTART, expect_recompile=True).ok
    stale = _component(
        tmp_path / "b", RESTART.timestamp() + 50, RESTART.timestamp() - 4000
    )
    assert not dc.check_compiled(stale, RESTART, expect_recompile=True).ok


def test_no_compiled_files_fails(tmp_path):
    (tmp_path / "localshift").mkdir()
    assert not dc.check_compiled(tmp_path / "localshift", RESTART, False).ok


def test_main_exit_codes(tmp_path, capsys, monkeypatch):
    def write(name, ents):
        path = tmp_path / name
        path.write_text(
            json.dumps({
                "meta": {},
                "groups": {"g": [{"entity_id": eid, **e} for eid, e in ents.items()]},
            })
        )
        return path

    good = write("good.json", _dump())
    broken_ents = copy.deepcopy(_dump())
    broken_ents[dc.AUTOMATION]["state"] = "off"
    broken = write("broken.json", broken_ents)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log = tmp_path / "ha.log"
    ls = "[custom_components.localshift.engine.optimizer_facade]"
    log.write_text(
        "\n".join(
            f"{stamp}.000 INFO (MainThread) {ls} Pre-charge decision: x"
            for _ in range(2)
        )
    )

    base = ["--before", str(good), "--log", str(log)]
    assert dc.main([*base, "--after", str(good)]) == 0
    assert dc.main([*base, "--after", str(broken)]) == 1
    assert "FAIL  automation enabled" in capsys.readouterr().out

    # Before the first health tick nothing is judged, even a broken switch.
    unticked = copy.deepcopy(broken_ents)
    unticked[dc.HEALTH]["state"] = "0/0"
    after = str(write("unticked.json", unticked))
    assert dc.main([*base, "--after", after]) == dc.NOT_SETTLED_EXIT
    out = capsys.readouterr().out
    assert "NOT SETTLED: re-run later" in out
    assert "FAIL" not in out and "PASS" not in out

    # --wait-settled reads the log over the API, so it refuses --log.
    with pytest.raises(SystemExit) as usage:
        dc.main([*base, "--after", after, "--wait-settled", "60"])
    assert usage.value.code == 2 != dc.NOT_SETTLED_EXIT

    # --wait-settled re-fetches until the tick lands, then judges.
    api = ["--before", str(good), "--after", after]
    monkeypatch.setattr(dc, "fetch_live_log", lambda: log.read_text().splitlines())
    monkeypatch.setattr(dc, "SETTLE_POLL_S", 0)
    fetches = iter([unticked, _dump()])
    monkeypatch.setattr(dc, "fetch_live_states", lambda: next(fetches))
    assert dc.main([*api, "--wait-settled", "60"]) == 0
    # A deadline that passes before the tick judges anyway: a sensor the deploy
    # broke reads "unknown" for good and must fail, not wait forever.
    monkeypatch.setattr(dc, "fetch_live_states", lambda: unticked)
    assert dc.main([*api, "--wait-settled", "0"]) == 1
    assert "judging anyway" in capsys.readouterr().out


def test_main_reads_expected_changes_and_allow_flag(tmp_path, capsys, monkeypatch):
    def write(name, ents):
        path = tmp_path / name
        path.write_text(
            json.dumps({
                "meta": {},
                "groups": {"g": [{"entity_id": eid, **e} for eid, e in ents.items()]},
            })
        )
        return path

    before_ents, after_ents = _e4c166f_pair()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log = tmp_path / "ha.log"
    ls = "[custom_components.localshift.engine.optimizer_facade]"
    log.write_text(
        "\n".join(
            f"{stamp}.000 INFO (MainThread) {ls} Pre-charge decision: x"
            for _ in range(2)
        )
    )
    base = [
        "--before",
        str(write("before.json", before_ents)),
        "--after",
        str(write("after.json", after_ents)),
        "--log",
        str(log),
    ]

    # Nothing declared (no file): the readout change fails.
    monkeypatch.setattr(
        dc, "expected_changes_path", lambda _c=None: tmp_path / "none.json"
    )
    assert dc.main(base) == 1
    assert "FAIL  config_options identical" in capsys.readouterr().out

    # The manual flag allows it, and is repeatable.
    flags = ["--allow-config-change", "pricing_source"]
    assert dc.main([*base, *flags, "--allow-config-change", "other"]) == 0
    assert "allowed: pricing_source" in capsys.readouterr().out

    # Declared in the repo file: the e4c166f ship passes.
    declared = _write_expected(
        tmp_path,
        {
            "expires": (dc.date.today() + timedelta(days=3)).isoformat(),
            "config_options": {
                "pricing_source": {"old": "amber", "new": "amber_express"}
            },
        },
    )
    monkeypatch.setattr(dc, "expected_changes_path", lambda _c=None: declared)
    assert dc.main(base) == 0
    out = capsys.readouterr().out
    assert "PASS  entity health" in out
    assert "expected: pricing_source 'amber'->'amber_express'" in out

    # A broken declaration declares nothing: a NOTE and an ordinary verdict, not
    # a usage error (exit 2 would hold the ship that carries the fix).
    _write_expected(tmp_path, "{not json")
    assert dc.main(base) == 1
    out = capsys.readouterr().out
    assert "NOTE  ignoring expected-changes.json" in out
    assert "FAIL  config_options identical" in out


def _health(ents, statuses: dict[str, str]):
    ents[dc.HEALTH]["state"] = (
        f"{sum(s == 'ok' for s in statuses.values())}/{len(statuses)}"
    )
    ents[dc.HEALTH]["attributes"] = {
        "entities": {},
        "localshift_entities": {
            eid: {"entity_id": eid, "status": s} for eid, s in statuses.items()
        },
    }
    return ents


ACCURACY = "sensor.localshift_forecast_accuracy"


def test_unknown_since_restart_is_not_settled():
    before = _health(_dump(), {ACCURACY: "ok", "sensor.localshift_net_cost": "ok"})
    after = _health(_dump(), {ACCURACY: "unknown", "sensor.localshift_net_cost": "ok"})
    assert ACCURACY in dc.not_settled(before, after)


@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("ok", "unavailable"),  # a real failure, not a slow first value
        ("unknown", "unknown"),  # already unknown before the restart
    ],
)
def test_other_health_drops_are_judged(was, now):
    before = _health(_dump(), {ACCURACY: was, "sensor.localshift_net_cost": "ok"})
    after = _health(_dump(), {ACCURACY: now, "sensor.localshift_net_cost": "ok"})
    assert dc.not_settled(before, after) is None


def test_wait_settled_polls_until_settled_or_timeout():
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    unticked = _dump()
    unticked[dc.HEALTH]["state"] = "0/0"
    fetches = iter([unticked, OSError("connection refused"), _dump()])

    def fetch():
        item = next(fetches)
        if isinstance(item, Exception):
            raise item
        return item

    kw = {"sleep": sleep, "clock": lambda: clock[0]}
    settled = dc.wait_settled(_dump(), unticked, 120, fetch=fetch, **kw)
    assert dc.not_settled(_dump(), settled) is None
    assert clock[0] == 3 * dc.SETTLE_POLL_S

    clock[0] = 0.0
    stuck = dc.wait_settled(_dump(), unticked, 50, fetch=lambda: unticked, **kw)
    assert dc.not_settled(_dump(), stuck) is not None
    assert clock[0] == 50


SYDNEY = datetime(2026, 10, 14, 12, 0).astimezone().tzinfo


def _plan_ents(now, actions, *, backstop=False, slack=90.0, opts=None):
    ents = _dump()
    ents[dc.SUMMARY]["attributes"].update(
        precharge_backstop_active=backstop, precharge_runway_slack_min=slack
    )
    window = {"demand_window_start": "15:00:00", "demand_window_end": "21:00:00"}
    if opts is not None:
        ents[dc.SUMMARY]["attributes"]["config_options"] = {**window, **opts}
    else:
        ents[dc.SUMMARY]["attributes"]["config_options"].update(window)
    ents[dc.PLAN]["attributes"]["decisions"] = [
        {
            "timestamp_iso": (now + timedelta(minutes=5 * i)).isoformat(),
            "slot_interval_minutes": 5,
            "action": action,
        }
        for i, action in enumerate(actions)
    ]
    return ents


def test_preflight_clear_plan_passes():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    assert _failed(dc.preflight(_plan_ents(now, ["hold"] * 12), now)) == []


def test_preflight_refuses_a_charge_in_flight_or_within_30_minutes():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    soon = ["hold"] * 5 + ["charge_grid_boost"] + ["hold"] * 6
    assert _failed(dc.preflight(_plan_ents(now, soon), now)) == [
        "no grid charge within 30 min"
    ]
    later = ["hold"] * 7 + ["charge_grid_boost"]
    assert _failed(dc.preflight(_plan_ents(now, later), now)) == []
    # The current slot started before now but is still running.
    running = _plan_ents(now - timedelta(minutes=2), ["charge_grid"] + ["hold"] * 6)
    assert _failed(dc.preflight(running, now)) == ["no grid charge within 30 min"]


def test_preflight_refuses_backstop_and_thin_runway():
    now = datetime(2026, 10, 14, 13, 0, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 8, backstop=True, slack=7.0)
    assert _failed(dc.preflight(ents, now)) == [
        "backstop not active",
        "runway slack over 30 min",
    ]


def test_preflight_skips_runway_when_no_precharge_needed():
    # SOC at target: slack is pure time to the window (30.0 at 14:25 in the field).
    now = datetime(2026, 10, 14, 14, 25, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 8, slack=30.0)
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=100.0)
    assert _failed(dc.preflight(ents, now)) == []
    runway = dc.preflight(ents, now)[-1]
    assert runway.ok and "skipped" in runway.detail


def _runway(soc, target_opts, slack=7.0):
    now = datetime(2026, 10, 14, 13, 0, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 8, slack=slack, opts=target_opts)
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=soc)
    return _failed(dc.preflight(ents, now))


def test_preflight_runway_skip_boundaries():
    at = {"battery_target": 95.0}
    assert _runway(95.0, at) == []
    assert _runway(94.9, at) == ["runway slack over 30 min"]
    assert _runway(None, at) == ["runway slack over 30 min"]
    # A missing battery_target keeps the slack check (the window is still set).
    assert _runway(100.0, {}) == ["runway slack over 30 min"]


def test_preflight_refuses_just_before_the_demand_window():
    name = f"over {dc.DW_START_BUFFER_MIN} min before the demand window"
    for clock, refused in [((14, 49), False), ((14, 51), True), ((14, 58), True)]:
        now = datetime(2026, 10, 14, *clock, tzinfo=SYDNEY)
        ents = _plan_ents(now, ["hold"] * 8, slack=90.0)
        ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=100.0)
        assert (_failed(dc.preflight(ents, now)) == [name]) is refused


def test_preflight_still_checks_runway_when_precharge_needed():
    now = datetime(2026, 10, 14, 13, 0, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 8, slack=7.0)
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=60.0)
    assert _failed(dc.preflight(ents, now)) == ["runway slack over 30 min"]


def test_preflight_cli_exits_2_on_an_internal_error(monkeypatch, capsys):
    def boom():
        raise RuntimeError("HA unreachable")

    monkeypatch.setattr(dc, "fetch_live_states", boom)
    assert dc.main(["--preflight"]) == 2
    err = capsys.readouterr().err
    assert "RuntimeError: HA unreachable" in err
    assert "Traceback" in err


def test_preflight_uses_the_configured_window():
    opts = {"demand_window_start": "14:55:00", "demand_window_end": "21:00:00"}
    at = datetime(2026, 10, 14, 14, 56, tzinfo=SYDNEY)
    assert _failed(dc.preflight(_plan_ents(at, ["hold"] * 8, opts=opts), at)) == [
        "outside the demand window"
    ]
    after = datetime(2026, 10, 14, 21, 5, tzinfo=SYDNEY)
    assert (
        _failed(dc.preflight(_plan_ents(after, ["hold"] * 8, opts=opts), after)) == []
    )


def test_preflight_cli_exit_codes(monkeypatch, capsys):
    now = datetime.now().astimezone()
    monkeypatch.setattr(dc, "fetch_live_states", lambda: _plan_ents(now, ["hold"] * 12))
    code = dc.main(["--preflight"])
    in_dw = "15:00" <= now.strftime("%H:%M") < "21:00"
    mins = now.hour * 60 + now.minute
    near = 15 * 60 - dc.DW_START_BUFFER_MIN < mins < 15 * 60
    assert code == (1 if in_dw or near else 0)
    monkeypatch.setattr(
        dc, "fetch_live_states", lambda: _plan_ents(now, ["charge_grid_boost"] * 12)
    )
    assert dc.main(["--preflight"]) == 1
    assert "FAIL  no grid charge within 30 min" in capsys.readouterr().out


def _readable_refusals(ents):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    return [c for c in dc.preflight(ents, now) if not c.ok]


def test_preflight_healthy_dump_is_readable():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    checks = dc.preflight(_plan_ents(now, ["hold"] * 12), now)
    readable = next(c for c in checks if c.name == "plan and summary readable")
    assert readable.ok and _failed(checks) == []


@pytest.mark.parametrize("eid", [dc.PLAN, dc.SUMMARY])
def test_preflight_refuses_a_missing_entity(eid):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    del ents[eid]
    failed = _readable_refusals(ents)
    assert [c.name for c in failed][0] == "plan and summary readable"
    assert f"{eid} is missing" in failed[0].detail


@pytest.mark.parametrize("eid", [dc.PLAN, dc.SUMMARY])
@pytest.mark.parametrize("state", ["unavailable", "unknown", "error", "failed", ""])
def test_preflight_refuses_a_state_that_is_not_healthy(eid, state):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    ents[eid]["state"] = state
    failed = _readable_refusals(ents)
    assert f"{eid} is {state!r}" in failed[0].detail
    assert "computed" in failed[0].detail or "success" in failed[0].detail


@pytest.mark.parametrize("decisions", [None, {}, ""])
def test_preflight_refuses_decisions_that_are_not_a_list(decisions):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    ents[dc.PLAN]["attributes"]["decisions"] = decisions
    assert "plan has no decisions list" in _readable_refusals(ents)[0].detail


def test_preflight_absent_decisions_attribute_is_refused_but_empty_list_is_not():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    del ents[dc.PLAN]["attributes"]["decisions"]
    assert "plan has no decisions list" in _readable_refusals(ents)[0].detail
    ents[dc.PLAN]["attributes"]["decisions"] = []
    assert _readable_refusals(ents) == []


def test_preflight_raises_on_a_slot_without_an_action():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["charge_grid"] * 3)
    for slot in ents[dc.PLAN]["attributes"]["decisions"]:
        slot["act"] = slot.pop("action")
    with pytest.raises(KeyError):
        dc.preflight(ents, now)


def test_preflight_cli_exits_2_on_a_slot_without_an_action(monkeypatch, capsys):
    now = datetime.now().astimezone()
    ents = _plan_ents(now, ["hold"] * 3)
    for slot in ents[dc.PLAN]["attributes"]["decisions"]:
        del slot["action"]
    monkeypatch.setattr(dc, "fetch_live_states", lambda: ents)
    assert dc.main(["--preflight"]) == 2
    assert "KeyError" in capsys.readouterr().err


@pytest.mark.parametrize("value", [None, "yes", 1])
def test_preflight_refuses_an_absent_or_non_bool_backstop_flag(value):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    attrs = ents[dc.SUMMARY]["attributes"]
    del attrs["precharge_backstop_active"]
    assert "precharge_backstop_active" in _readable_refusals(ents)[0].detail
    if value is not None:
        attrs["precharge_backstop_active"] = value
        assert "precharge_backstop_active" in _readable_refusals(ents)[0].detail


@pytest.mark.parametrize("key", ["demand_window_start", "demand_window_end"])
def test_preflight_refuses_a_missing_demand_window(key):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    del ents[dc.SUMMARY]["attributes"]["config_options"][key]
    assert f"config_options has no {key}" in _readable_refusals(ents)[0].detail
    ents[dc.SUMMARY]["attributes"]["config_options"][key] = None
    assert f"config_options has no {key}" in _readable_refusals(ents)[0].detail


def test_preflight_refuses_an_absent_config_options():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    del ents[dc.SUMMARY]["attributes"]["config_options"]
    failed = _readable_refusals(ents)
    assert "summary has no config_options attribute" in failed[0].detail


def test_preflight_refuses_everything_unreadable():
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    assert "plan and summary readable" in _failed(dc.preflight({}, now))


def test_preflight_refuses_a_missing_runway_slack_below_target():
    now = datetime(2026, 10, 14, 13, 0, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 8, slack=None)
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=60.0)
    checks = dc.preflight(ents, now)
    assert _failed(checks) == ["runway slack over 30 min"]
    assert "could not be read" in checks[-1].detail
    # Unknown SOC keeps the check too; at or above target it is skipped.
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=None)
    assert _failed(dc.preflight(ents, now)) == ["runway slack over 30 min"]
    ents[dc.SUMMARY]["attributes"].update(initial_soc_pct=100.0)
    assert _failed(dc.preflight(ents, now)) == []


def test_preflight_cli_exits_1_when_the_plan_is_unreadable(monkeypatch, capsys):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    del ents[dc.PLAN]
    monkeypatch.setattr(dc, "fetch_live_states", lambda: ents)
    assert dc.main(["--preflight"]) == 1
    assert "FAIL  plan and summary readable" in capsys.readouterr().out


# --wait-restart: the after dump may only be taken once HA has really restarted.

STARTED = datetime(2026, 10, 15, 21, 5, 30)


def _fake_clock(step=3.0):
    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += step

    return clock, sleep


def _no_logbook(start, end):
    return []


def _log_starting(ts: datetime) -> list[str]:
    return [f"{ts:%Y-%m-%d %H:%M:%S}.123 WARNING (MainThread) [x] first line"]


def test_wait_restart_passes_after_down_and_up():
    ups = iter([True, False, False, True])  # still up, shutting down, down, back
    logs = iter([_log_starting(STARTED + timedelta(seconds=40))])
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        STARTED,
        60,
        up=lambda: next(ups),
        fetch_log=lambda: next(logs),
        fetch_logbook=_no_logbook,
        sleep=sleep,
        clock=clock,
    )
    assert reason is None


def test_wait_restart_refuses_the_old_process_log():
    # API keeps answering during shutdown with the pre-restart log, whose LATER
    # lines are recent: only its first timestamp says when the process started.
    old_log = _log_starting(STARTED - timedelta(hours=13)) + _log_starting(
        STARTED + timedelta(seconds=5)
    )
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        STARTED,
        30,
        up=lambda: True,
        fetch_log=lambda: old_log,
        fetch_logbook=_no_logbook,
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "no restart after 21:05:30" in reason


def test_wait_restart_reports_down_without_new_log():
    ups = iter([False] * 100)
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        STARTED,
        30,
        up=lambda: next(ups),
        fetch_log=lambda: [],
        fetch_logbook=_no_logbook,
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "API went down" in reason


def test_wait_restart_unreadable_log_keeps_waiting():
    def boom():
        raise OSError("connection reset")

    clock, sleep = _fake_clock()
    with pytest.raises(dc.StartTimeUnknown):
        dc.wait_restart(
            STARTED,
            9,
            up=lambda: True,
            fetch_log=boom,
            fetch_logbook=_no_logbook,
            sleep=sleep,
            clock=clock,
        )


def test_wait_restart_down_then_old_process_answering_still_fails():
    # An API blip is not a restart: the log must still show a new start.
    ups = iter([False, False] + [True] * 100)
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        STARTED,
        30,
        up=lambda: next(ups),
        fetch_log=lambda: _log_starting(STARTED - timedelta(hours=13)),
        fetch_logbook=_no_logbook,
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "API went down" in reason


def test_restart_time_in_the_future_is_refused():
    now = datetime(2026, 10, 15, 21, 5, 0)
    with pytest.raises(ValueError):
        dc.restart_issued_at("21:05:30", now)


def test_restart_time_across_midnight_takes_the_full_date():
    now = datetime(2026, 10, 16, 0, 0, 10)
    assert dc.restart_issued_at("2026-10-15 23:59:40", now) == datetime(
        2026, 10, 15, 23, 59, 40
    )
    assert dc.restart_issued_at("00:00:05", now) == datetime(2026, 10, 16, 0, 0, 5)


class _Resp:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body.encode()


@pytest.mark.parametrize(
    ("body", "up"),
    [('{"state": "RUNNING"}', True), ('{"state": "STARTING"}', False), ("{}", False)],
)
def test_api_up_means_ha_reports_running(monkeypatch, body, up):
    monkeypatch.setenv("HA_URL", "http://ha.invalid:8123")
    monkeypatch.setenv("HA_TOKEN", "t")
    assert dc._api_up(urlopen=lambda req, timeout: _Resp(body)) is up


# --- #1254: HA's start time comes from the logbook, the log is the fallback ---

EPOCH = datetime(2026, 11, 5, 10, 0, 0)  # host-local, as --wait-restart takes it


@pytest.fixture(autouse=True)
def sydney(monkeypatch):
    """Pin the host zone (CI runs UTC) so local and zoned times line up."""
    import time

    monkeypatch.setenv("TZ", "Australia/Sydney")  # +11:00 in November
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    "line",
    [
        "2026-11-05 10:00:07.123456 WARNING (MainThread) [x] old format",
        "2026-11-05T10:00:07.123456 WARNING (MainThread) [x] ISO T, no zone",
        "[2026-11-05 10:00:07.123] WARNING bracketed",
        "2026-11-05 10:00:07,123 WARNING comma fraction",
        "2026-11-05 10:00:07 WARNING no fraction",
    ],
)
def test_log_time_reads_unzoned_formats_as_host_local(line):
    assert dc._log_time(line) == datetime(2026, 11, 5, 10, 0, 7)


@pytest.mark.parametrize(
    "line",
    [
        "2026-11-04T23:00:07.123456+00:00 WARNING utc offset",
        "2026-11-04T23:00:07.123456Z WARNING zulu",
        "2026-11-05T10:00:07.123456+1100 WARNING compact offset",
        "[2026-11-05 10:00:07+11:00] WARNING bracketed, offset, no fraction",
        "2026-11-04 23:00:07,5Z WARNING space separator, comma, zulu",
    ],
)
def test_log_time_reads_a_zone_exactly(line, sydney):
    assert dc._log_time(line) == datetime(2026, 11, 5, 10, 0, 7)


@pytest.mark.parametrize(
    "line", ["", "  continuation", "Traceback (most recent call last):", "2026-11-05"]
)
def test_log_time_ignores_non_timestamp_lines(line):
    assert dc._log_time(line) is None


def _started(when="2026-11-05T10:00:30+11:00"):
    return {
        "when": when,
        "name": "Home Assistant",
        "message": "started",
        "domain": "homeassistant",
    }


def _other(when="2026-11-05T10:05:00+11:00"):
    return {"when": when, "name": "Light", "message": "turned on", "domain": "light"}


NOW_AWARE = datetime(2026, 11, 5, 11, 0, 0, tzinfo=timezone(timedelta(hours=11)))


def _verdict(logbook, log, epoch=EPOCH, now=NOW_AWARE):
    return dc.ha_started_since(
        epoch,
        now,
        fetch_logbook=logbook if callable(logbook) else (lambda s, e: logbook),
        fetch_log=lambda: log,
    )


OLD_LOG = ["2026-11-05 10:00:07.123456 INFO (MainThread) [x] first"]
STALE_LOG = ["2026-11-05 03:00:07.123456 INFO (MainThread) [x] first"]


def test_logbook_start_decides_even_with_an_empty_log():
    assert _verdict([_started()], []) is True


def test_logbook_start_before_the_epoch_does_not_count():
    assert _verdict([_started("2026-11-05T09:00:00+11:00"), _other()], []) is False


def test_logbook_no_with_other_entries_and_a_quiet_log_is_a_no():
    assert _verdict([_other()], STALE_LOG) is False


def test_logbook_no_with_other_entries_and_an_empty_log_is_a_no():
    assert _verdict([_other()], []) is False


def test_logbook_no_that_disagrees_with_the_log_is_cannot_tell():
    # Logbook recorded other entries but no start; the log says HA started
    # after the epoch. One of them is wrong, so no verdict.
    assert _verdict([_other()], OLD_LOG) is None


def test_empty_logbook_falls_back_to_the_log():
    assert _verdict([], OLD_LOG) is True
    assert _verdict([], STALE_LOG) is False


def test_empty_logbook_and_empty_log_is_cannot_tell():
    assert _verdict([], []) is None


def test_logbook_entries_before_the_epoch_alone_are_not_a_recording():
    assert _verdict([_other("2026-11-05T09:30:00+11:00")], []) is None


def test_logbook_error_falls_back_to_the_log():
    def boom(start, end):
        raise OSError("refused")

    assert _verdict(boom, OLD_LOG) is True
    assert _verdict(boom, []) is None


def test_unreadable_log_alone_does_not_hide_a_logbook_start():
    def boom():
        raise OSError("reset")

    assert (
        dc.ha_started_since(
            EPOCH, NOW_AWARE, fetch_logbook=lambda s, e: [_started()], fetch_log=boom
        )
        is True
    )


def test_logbook_is_read_in_6h_windows_newest_first_and_stops_at_a_hit():
    epoch = datetime(2026, 11, 4, 20, 0, 0)  # 15 h before now: three windows
    seen = []

    def logbook(start, end):
        seen.append((start, end))
        return [_started("2026-11-05T05:00:00+11:00")] if len(seen) == 2 else []

    assert _verdict(logbook, [], epoch=epoch) is True
    assert len(seen) == 2
    assert seen[0][1] == NOW_AWARE
    assert seen[0][0] == NOW_AWARE - timedelta(hours=6)
    assert seen[1][1] == seen[0][0]
    assert all(end - start <= timedelta(hours=6) for start, end in seen)


def test_logbook_windows_end_at_the_epoch():
    epoch = datetime(2026, 11, 5, 4, 30, 0)
    seen = []

    def logbook(start, end):
        seen.append((start, end))
        return [_other()]

    assert _verdict(logbook, [], epoch=epoch) is False
    assert seen[-1][0] == epoch.astimezone()
    assert len(seen) == 2


def test_epoch_older_than_14_days_is_not_read_from_the_logbook():
    calls = []

    def logbook(start, end):
        calls.append(1)
        return [_started()]

    september = ["2026-09-01 00:00:00.1 INFO (MainThread) [x] first"]
    assert _verdict(logbook, september, epoch=datetime(2026, 10, 1)) is False
    assert calls == []
    assert _verdict(logbook, [], epoch=datetime(2026, 10, 1, 0, 0, 0)) is None


def test_fetch_live_logbook_requests_the_window(monkeypatch):
    import io

    captured = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        return Resp(json.dumps([_started()]).encode())

    monkeypatch.setattr(dc, "_ha_credentials", lambda: ("http://ha.invalid", "tok"))
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    start = datetime(2026, 11, 5, 5, 0, 0, tzinfo=dc.timezone.utc)
    end = start + timedelta(hours=6)
    assert dc.fetch_live_logbook(start, end) == [_started()]
    assert captured["url"].startswith(
        "http://ha.invalid/api/logbook/2026-11-05T05:00:00+00:00?end_time="
    )
    assert "2026-11-05T11%3A00%3A00%2B00%3A00" in captured["url"]
    assert captured["auth"] == "Bearer tok"


def test_wait_restart_passes_on_a_logbook_start_with_an_empty_log():
    clock, sleep = _fake_clock()
    # Relative to the real clock: wait_restart reads datetime.now(), and an
    # epoch older than LOGBOOK_LIMIT is never read from the logbook, so a fixed
    # date stopped passing once it fell outside that limit.
    started = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
    came_up = (started + timedelta(seconds=30)).astimezone().isoformat()
    reason = dc.wait_restart(
        started,
        30,
        up=lambda: True,
        fetch_log=lambda: [],
        fetch_logbook=lambda s, e: [_started(came_up)],
        sleep=sleep,
        clock=clock,
    )
    assert reason is None


def test_wait_restart_a_definite_no_is_a_failure_not_cannot_tell():
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        datetime(2026, 11, 5, 10, 0, 0),
        9,
        up=lambda: True,
        fetch_log=lambda: STALE_LOG,
        fetch_logbook=lambda s, e: [_other()],
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "no restart after" in reason


def test_wait_restart_inconclusive_throughout_raises_cannot_tell():
    clock, sleep = _fake_clock()
    with pytest.raises(dc.StartTimeUnknown, match="cannot tell"):
        dc.wait_restart(
            datetime(2026, 11, 5, 10, 0, 0),
            9,
            up=lambda: True,
            fetch_log=lambda: [],
            fetch_logbook=_no_logbook,
            sleep=sleep,
            clock=clock,
        )


def test_wait_restart_never_up_is_a_plain_timeout():
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        datetime(2026, 11, 5, 10, 0, 0),
        9,
        up=lambda: False,
        fetch_log=lambda: [],
        fetch_logbook=_no_logbook,
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "no restart after" in reason


def test_main_wait_restart_cannot_tell_exits_2(monkeypatch, capsys):
    def unknown(started, timeout):
        raise dc.StartTimeUnknown("cannot tell when HA started")

    monkeypatch.setattr(dc, "wait_restart", unknown)
    assert dc.main(["--wait-restart", "00:00:00"]) == 2
    assert "cannot tell" in capsys.readouterr().out


def test_ha_credentials_come_from_the_entity_dump_resolver(monkeypatch):
    monkeypatch.setenv("HA_URL", "http://ha.invalid/")
    monkeypatch.setenv("HA_TOKEN", "tok")
    assert dc._ha_credentials() == ("http://ha.invalid", "tok")


def test_logbook_entries_without_a_usable_time_are_skipped():
    entries = [{"message": "started", "domain": "homeassistant"}, {"when": "junk"}]
    assert _verdict(entries, []) is None


def test_logbook_time_without_a_zone_is_host_local():
    assert _verdict([_started("2026-11-05T10:00:30")], []) is True
    assert _verdict([_started("2026-11-05T09:00:30")], []) is None


def test_main_wait_restart_reports_restarted(monkeypatch, capsys):
    monkeypatch.setattr(dc, "wait_restart", lambda started, timeout: None)
    assert dc.main(["--wait-restart", "2026-01-01 00:00:00"]) == 0
    assert "restarted: HA came back" in capsys.readouterr().out


def test_main_wait_restart_reports_not_restarted(monkeypatch, capsys):
    monkeypatch.setattr(dc, "wait_restart", lambda started, timeout: "no restart")
    assert dc.main(["--wait-restart", "2026-01-01 00:00:00"]) == 1
    assert "no restart" in capsys.readouterr().out


def test_main_wait_restart_refuses_a_future_time():
    with pytest.raises(SystemExit) as exc:
        dc.main(["--wait-restart", "2099-01-01 00:00:00"])
    assert exc.value.code == 2


def test_logbook_json_that_is_not_a_list_is_unusable():
    assert _verdict({"message": "oops"}, OLD_LOG) is True  # log fallback decides
    assert _verdict({"message": "oops"}, []) is None


def test_wait_restart_old_process_polls_do_not_decide_after_the_restart():
    # Old process answers first (its log says "not yet"), then HA goes down and
    # comes back unreadable: nothing after the restart says "no", so no verdict.
    ups = iter([True, False, True, True, True, True])
    logs = iter([STALE_LOG, [], [], [], []])
    books = iter([[_other()], [], [], [], []])
    clock, sleep = _fake_clock()
    with pytest.raises(dc.StartTimeUnknown):
        dc.wait_restart(
            datetime(2026, 11, 5, 10, 0, 0),
            15,
            up=lambda: next(ups),
            fetch_log=lambda: next(logs),
            fetch_logbook=lambda s, e: next(books, []),
            sleep=sleep,
            clock=clock,
        )


def test_wait_restart_a_no_after_the_restart_still_fails():
    ups = iter([True, False] + [True] * 20)
    clock, sleep = _fake_clock()
    reason = dc.wait_restart(
        datetime(2026, 11, 5, 10, 0, 0),
        15,
        up=lambda: next(ups),
        fetch_log=lambda: STALE_LOG,
        fetch_logbook=lambda s, e: [_other()],
        sleep=sleep,
        clock=clock,
    )
    assert reason is not None and "API went down" in reason


# ---------------------------------------------------------------------------
# #1268: operator edits and same-window DW entry moves
# ---------------------------------------------------------------------------

# The test log's first line is 10:08:02, the restart. Baseline 10:00.
_REAL_FETCH = dc.fetch_config_entry_modified


# Built at call time, in the local zone, as the log's naive restart time is read.
def _local(hour: int, minute: int) -> datetime:
    return datetime(2026, 10, 14, hour, minute).astimezone()


BASELINE = (10, 0)
EDIT_BETWEEN = (10, 4)
EDIT_BEFORE_BASELINE = (9, 30)
EDIT_AFTER_RESTART = (10, 15)


def _dw_pair(before_soc, after_soc):
    before, after = _dump(), _dump()
    before[dc.SUMMARY]["attributes"]["dw_entry_soc_pct"] = before_soc
    after[dc.SUMMARY]["attributes"]["dw_entry_soc_pct"] = after_soc
    return before, after


def _dw_run(before_soc, after_soc, modified_at=None):
    before, after = _dw_pair(before_soc, after_soc)
    checks = _run(
        before=before,
        after=after,
        baseline_at=_local(*BASELINE),
        config_modified_at=_local(*modified_at) if modified_at else None,
    )
    return next(c for c in checks if c.name == "projected DW entry")


def test_dw_entry_rise_passes_with_no_input_change():
    check = _dw_run(73.0, 97.43)
    assert check.ok and "rise, informational" in check.detail


def test_dw_entry_drop_within_tolerance_passes():
    assert _dw_run(98.0, 98.0 - dc.DW_ENTRY_TOLERANCE_PCT).ok


def test_dw_entry_drop_beyond_tolerance_with_no_input_change_fails():
    check = _dw_run(100.0, 73.0)
    assert not check.ok and "drop beyond" in check.detail


def test_dw_entry_drop_with_identical_options_fails_despite_a_recent_edit():
    """A notify, weather or dry-run edit the planner does not read excuses nothing."""
    check = _dw_run(100.0, 40.0, modified_at=EDIT_BETWEEN)
    assert not check.ok and "drop beyond" in check.detail


def test_dw_entry_drop_after_a_planner_option_changed_is_informational():
    before, after = _dw_pair(100.0, 73.0)
    before[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 95.0
    after[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 80.0
    checks = _run(
        before=before,
        after=after,
        baseline_at=_local(*BASELINE),
        config_modified_at=_local(*EDIT_BETWEEN),
    )
    check = next(c for c in checks if c.name == "projected DW entry")
    assert check.ok and "drop, informational" in check.detail


def test_dw_entry_drop_after_a_planner_option_changed_without_proof_fails():
    before, after = _dw_pair(100.0, 73.0)
    after[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 80.0
    checks = _run(before=before, after=after, baseline_at=_local(*BASELINE))
    check = next(c for c in checks if c.name == "projected DW entry")
    assert not check.ok


@pytest.mark.parametrize(
    "modified_at",
    [None, EDIT_BEFORE_BASELINE, EDIT_AFTER_RESTART],
    ids=["no-timestamp", "before-the-baseline", "after-the-restart"],
)
def test_dw_entry_drop_without_a_provable_edit_still_fails(modified_at):
    before, after = _dw_pair(100.0, 73.0)
    after[dc.SUMMARY]["attributes"]["config_options"]["battery_target"] = 80.0
    checks = _run(
        before=before,
        after=after,
        baseline_at=_local(*BASELINE),
        config_modified_at=_local(*modified_at) if modified_at else None,
    )
    check = next(c for c in checks if c.name == "projected DW entry")
    assert not check.ok


def _config_run(modified_at, *, declared=None):
    before, after = _dump(), _dump()
    after[dc.SUMMARY]["attributes"]["config_options"]["max_pre_charge_price"] = 0.25
    before[dc.SUMMARY]["attributes"]["config_options"]["max_pre_charge_price"] = 0.2
    checks = _run(
        before=before,
        after=after,
        baseline_at=_local(*BASELINE),
        config_modified_at=_local(*modified_at) if modified_at else None,
        expected_config=declared,
    )
    return next(c for c in checks if c.name == "config_options identical")


def test_undeclared_change_after_the_baseline_is_informational():
    check = _config_run(EDIT_BETWEEN)
    assert check.ok
    assert "informational, not declared" in check.detail
    assert "max_pre_charge_price 0.2->0.25" in check.detail


@pytest.mark.parametrize(
    "modified_at",
    [None, EDIT_BEFORE_BASELINE, EDIT_AFTER_RESTART],
    ids=["no-timestamp", "old-timestamp", "after-the-restart"],
)
def test_undeclared_change_without_a_provable_edit_fails(modified_at):
    assert not _config_run(modified_at).ok


def test_a_declared_change_with_the_wrong_values_still_fails_despite_an_edit():
    declared = {"max_pre_charge_price": (0.2, 0.3)}
    check = _config_run(EDIT_BETWEEN, declared=declared)
    assert not check.ok and "declared" in check.detail


def test_edit_evidence_needs_every_time():
    base, edit = _local(*BASELINE), _local(*EDIT_BETWEEN)
    assert dc.operator_edit_evidence(base, NOW, edit)
    assert dc.operator_edit_evidence(None, NOW, edit) is None
    assert dc.operator_edit_evidence(base, None, edit) is None
    assert dc.operator_edit_evidence(base, NOW, None) is None


def test_dump_time_reads_pulled_at(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"meta": {"pulled_at": "2026-10-14T00:00:00+00:00"}}))
    assert dc.dump_time(good) == datetime(2026, 10, 14, tzinfo=UTC)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"groups": {}}))
    assert dc.dump_time(bad) is None
    assert dc.dump_time(tmp_path / "missing.json") is None


def test_the_config_entry_read_is_a_get_and_failures_read_as_no_proof(monkeypatch):
    import urllib.request

    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps([{"modified_at": 1_700_000_000.0}]).encode()

    def fake_urlopen(req, timeout=0):
        seen.append(req)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("HA_URL", "http://ha.invalid:8123")
    monkeypatch.setenv("HA_TOKEN", "t")
    got = _REAL_FETCH()
    assert got is not None and got.timestamp() == 1_700_000_000.0
    assert seen[0].get_method() == "GET"
    assert "/api/config/config_entries/entry" in seen[0].full_url

    def boom(req, timeout=0):
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert _REAL_FETCH() is None


def test_the_config_entry_read_without_credentials_is_no_proof(monkeypatch):
    for name in ("HA_URL", "HA_TOKEN", "HOMEASSISTANT_URL", "HOMEASSISTANT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")
    assert _REAL_FETCH() is None


def test_the_suite_blocks_live_ha_access_by_default():
    import urllib.request

    with pytest.raises(AssertionError, match="live HA"):
        urllib.request.urlopen("http://ha.invalid:8123/api/")
    assert dc.fetch_config_entry_modified() is None


@pytest.mark.parametrize("key", sorted(dc.NON_PLANNER_OPTION_KEYS))
def test_dw_drop_is_not_excused_by_an_option_the_planner_does_not_read(key):
    before, after = _dw_pair(100.0, 40.0)
    before[dc.SUMMARY]["attributes"]["config_options"][key] = "a"
    after[dc.SUMMARY]["attributes"]["config_options"][key] = "b"
    checks = _run(
        before=before,
        after=after,
        baseline_at=_local(*BASELINE),
        config_modified_at=_local(*EDIT_BETWEEN),
    )
    check = next(c for c in checks if c.name == "projected DW entry")
    assert not check.ok and "drop beyond" in check.detail


def _commanded_ents(**states):
    now = datetime(2026, 10, 14, 11, 2, tzinfo=SYDNEY)
    ents = _plan_ents(now, ["hold"] * 12)
    for eid, state in states.items():
        if state is not None:
            ents[eid] = {"state": state, "attributes": {}}
    return now, ents


def _preflight_detail(ents, now):
    return next(
        c for c in dc.preflight(ents, now) if c.name == "no charge commanded now"
    )


@pytest.mark.parametrize(
    ("entity", "state", "fails"),
    [
        (dc.CHARGE_FORCED, "on", True),
        (dc.CHARGE_FORCED, "off", False),
        (dc.BATTERY_MODE, "boost_charging", True),
        (dc.BATTERY_MODE, "grid_charging", True),
        (dc.BATTERY_MODE, "self_consumption", False),
        (dc.BATTERY_MODE, "hold", False),
    ],
)
def test_preflight_refuses_a_charge_commanded_right_now(entity, state, fails):
    now, ents = _commanded_ents(**{entity: state})
    check = _preflight_detail(ents, now)
    assert check.ok is not fails
    assert (entity in check.detail) is fails


@pytest.mark.parametrize("entity", [dc.CHARGE_FORCED, dc.BATTERY_MODE])
@pytest.mark.parametrize("state", [None, "unavailable", "unknown"])
def test_preflight_passes_as_unknown_when_the_entity_cannot_be_read(entity, state):
    now, ents = _commanded_ents(**{entity: state})
    check = _preflight_detail(ents, now)
    assert check.ok and check.detail.startswith("unknown") and entity in check.detail


def test_preflight_charge_commanded_does_not_hide_an_unrelated_failure():
    now, ents = _commanded_ents(**{dc.CHARGE_FORCED: "on"})
    assert "no charge commanded now" in _failed(dc.preflight(ents, now))


def test_preflight_passes_once_the_charge_has_ended():
    """20 Dec 14:40: the charge ended 14:37, so the entities read off/hold."""
    now, ents = _commanded_ents(**{
        dc.CHARGE_FORCED: "off",
        dc.BATTERY_MODE: "self_consumption",
    })
    assert _failed(dc.preflight(ents, now)) == []


# --- #1301: the declaration travels with the integration --------------------


def _container(tmp_path, declaration, *, unchanged=False):
    """Lay files out as the deployer's container has them.

    localshift.sh copies deploy_check.py and ha_entity_dump.py (only) into
    <config>/.deploy/localshift/tools and runs them there; the integration,
    with whatever ships in it, sits in <config>/custom_components/localshift.
    There is no repo, no deploy/ folder and no scripts/ next to the tools.
    """
    config = tmp_path / "config"
    tools = config / ".deploy" / "localshift" / "tools"
    tools.mkdir(parents=True)
    scripts = Path(dc.__file__).resolve().parent
    for name in ("deploy_check.py", "ha_entity_dump.py"):
        shutil.copy(scripts / name, tools / name)
    component = config / "custom_components" / "localshift"
    component.mkdir(parents=True)
    if declaration is not None:
        (component / "expected-changes.json").write_text(json.dumps(declaration))

    def write(name, ents):
        path = tmp_path / name
        path.write_text(
            json.dumps({
                "meta": {},
                "groups": {"g": [{"entity_id": eid, **e} for eid, e in ents.items()]},
            })
        )
        return path

    before_ents, after_ents = _e4c166f_pair()
    if unchanged:
        after_ents = before_ents
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log = tmp_path / "ha.log"
    ls = "[custom_components.localshift.engine.optimizer_facade]"
    log.write_text(
        "\n".join(
            f"{stamp}.000 INFO (MainThread) {ls} Pre-charge decision: x"
            for _ in range(2)
        )
    )
    return [
        sys.executable,
        str(tools / "deploy_check.py"),
        "--before",
        str(write("before.json", before_ents)),
        "--after",
        str(write("after.json", after_ents)),
        "--log",
        str(log),
    ]


def _declaration(days_ahead: int) -> dict:
    return {
        "expires": (dc.date.today() + timedelta(days=days_ahead)).isoformat(),
        "config_options": {"pricing_source": {"old": "amber", "new": "amber_express"}},
    }


def _config_line(run) -> str:
    return next(
        ln for ln in run.stdout.splitlines() if "config_options identical" in ln
    )


def test_a_declared_change_passes_from_the_deployers_tools_folder(tmp_path):
    run = subprocess.run(  # noqa: S603
        _container(tmp_path, _declaration(3)),
        capture_output=True,
        text=True,
        check=False,
    )
    line = _config_line(run)
    assert line.startswith("PASS") and "expected: pricing_source" in line, line
    assert run.returncode == 0, run.stdout


def test_an_undeclared_change_fails_from_the_deployers_tools_folder(tmp_path):
    run = subprocess.run(  # noqa: S603
        _container(tmp_path, None), capture_output=True, text=True, check=False
    )
    assert _config_line(run).startswith("FAIL")
    assert run.returncode == 1


def test_a_stale_declaration_fails_from_the_deployers_tools_folder(tmp_path):
    """A declaration left behind from an earlier ship must not hide this change."""
    run = subprocess.run(  # noqa: S603
        _container(tmp_path, _declaration(-1)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert _config_line(run).startswith("FAIL")
    assert "expired" in run.stdout
    assert run.returncode == 1


def _bad_declarations() -> dict[str, object]:
    no_expiry = _declaration(3)
    del no_expiry["expires"]
    return {
        "malformed": "{not json",
        "not-an-object": "[]",
        "no-expiry": no_expiry,
        "bad-date": {**_declaration(3), "expires": "soon"},
        "too-far-out": _declaration(dc.MAX_EXPIRY_DAYS + 1),
    }


@pytest.mark.parametrize("name", list(_bad_declarations()))
def test_an_unusable_declaration_declares_nothing_and_never_exits_2(tmp_path, name):
    """Exit 2 holds the ship, and the commit that fixes the file could not ship."""
    declaration = _bad_declarations()[name]

    def run(sub, **kwargs):
        cmd = _container(tmp_path / sub, None, **kwargs)
        component = tmp_path / sub / "config" / "custom_components" / "localshift"
        (component / "expected-changes.json").write_text(
            declaration if isinstance(declaration, str) else json.dumps(declaration)
        )
        return subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, check=False
        )

    changed = run("changed")
    assert changed.returncode == 1, changed.stdout
    assert "NOTE  ignoring expected-changes.json" in changed.stdout
    assert _config_line(changed).startswith("FAIL")

    unchanged = run("unchanged", unchanged=True)
    assert unchanged.returncode == 0, unchanged.stdout
    assert "NOTE  ignoring expected-changes.json" in unchanged.stdout


def test_an_expiry_inside_the_cap_is_accepted(tmp_path):
    run = subprocess.run(  # noqa: S603
        _container(tmp_path, _declaration(dc.MAX_EXPIRY_DAYS)),
        capture_output=True,
        text=True,
        check=False,
    )
    assert "expected: pricing_source" in _config_line(run)


def test_the_component_dir_argument_names_the_declaration(tmp_path):
    """The file sits where neither the repo nor the tools layout can reach it."""
    cmd = _container(tmp_path, None)
    shipped = tmp_path / "elsewhere" / "localshift"
    shipped.mkdir(parents=True)
    (shipped / "expected-changes.json").write_text(json.dumps(_declaration(3)))

    def run(*extra):
        return subprocess.run(  # noqa: S603
            [*cmd, *extra], capture_output=True, text=True, check=False
        )

    assert _config_line(run()).startswith("FAIL")
    assert "expected: pricing_source" in _config_line(
        run("--component-dir", str(shipped))
    )
