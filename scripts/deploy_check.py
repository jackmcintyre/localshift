#!/usr/bin/env python3
"""deploy_check.py — compare the live system before and after a deploy.

Takes two entity dumps written by ``scripts/ha_entity_dump.py`` (one from just
before the restart, one from after the planner has produced at least two
plans), plus the Home Assistant log, and checks the invariants a deploy must
not break. Prints a pass/fail table and exits 1 if any invariant fails.

A dump taken before the integration's first health tick (entity health reads
"0/0", or entities read "unknown" that were healthy before the restart) is not
judged: the script prints NOT SETTLED and exits 3. The tick lands 5-10
minutes after a restart; --wait-settled re-fetches the after state until then,
and if the deadline passes first it judges anyway: a sensor a deploy broke
reads "unknown" for good, and that must fail, not wait forever.

The Home Assistant log is truncated at every restart, so "since the restart"
is the whole file and the restart time is its first timestamp. Without --log
the log is fetched over the API: the network share keeps serving cached pages
of the previous log for minutes after a restart, so a file read there can
show the old restart time and a planner that looks stopped.

Projected DW entry normally compares the two dumps within a tolerance. A ship
staged before a demand window and restarted after it projects two different
windows, so when both dumps carry dw_entry_actual_at and the after value is
later, the check passes as "different window" unless the after projection is
below dw_entry_actual_target_pct minus the tolerance. A missing or unparseable
dw_entry_actual_at (an ISO timestamp with an offset is required) keeps the plain
comparison.

Same-window projected DW entry (#1268) fails only on a drop larger than
DW_ENTRY_TOLERANCE_PCT. A rise is never a failure and is reported as
informational. A drop beyond the tolerance is informational, not a failure,
only when a planner input provably changed after the baseline (see below).

Operator edits (#1268). The config entry's modified_at is read from HA (a
read-only GET of /api/config/config_entries/entry). When it falls after the
before dump's pulled_at and before the restart, an operator edit happened
between baseline and restart: undeclared config_options changes and a DW entry
drop are then reported as informational ("PASS ... informational"). A DW drop is
excused only when the planner's own config_options (the summary attribute)
differ between the dumps as well: a notify, weather or dry-run edit, or a
switch entity flip that is not in config_options, does not excuse it (declare
those in expected-changes.json). It is
entry-wide, not per option, and a change with no readable timestamp, one
before the baseline, or one after the restart (a startup migration) still
fails, as does a declared change whose values do not match.

Entity health judges the health sensor's per-entity entries. Every entry must be
healthy except an OPTIONAL one (its "category") that was already down, with the
same status, in the before dump: that is reported, not failed. A new optional
failure, or any unhealthy required or recommended entry, fails, as does
unreadable health data. The total may differ from the before dump: a
change can add or drop validated entities on purpose (#1241), and a lost
localshift entity already fails "entities present".

Intended config changes. "config_options identical" fails on any option whose
reported value changed, unless the change is declared in
custom_components/localshift/expected-changes.json. It ships inside the
integration, so it reaches the container with the code, and is found from the
repo layout or from the deployer's tools folder (<config>/.deploy/localshift/
tools, three levels above that folder). A missing file declares nothing:

  {"expires": "2026-12-30",
   "config_options": {"pricing_source": {"old": "amber", "new": "amber_express"}}}

A declaration is for one ship: entries need an "expires" date (compared with the
local date of the machine running the check, the container's), at most 30 days
ahead, and after it they are ignored (a NOTE is printed), so the change fails
like an undeclared one. Clearing a declaration is itself a ship, so the normal
route is to let it expire.

A declared change passes (reported as "expected: ...") only when both values
match; an undeclared or mismatched change still fails. A file that cannot be
used (malformed, unreadable, no expiry, expiry too far out) declares nothing: a
NOTE is printed and the verdict is an ordinary 0 or 1, never exit 2, which would
hold the ship that carries the fix. A PR that intentionally changes a
reported option adds an entry and an expiry a few days ahead; clear the entries
after a successful ship.
For a manual run, --allow-config-change KEY passes any change of KEY.

Run with --preflight (and no dumps) before reserving: it reads the live plan
and refuses (exit 1) inside the demand window, when a grid-charge slot starts
or is running within the next 30 minutes, or when the pre-charge backstop is
active or within 30 minutes of firing. A restart cuts off a charge in flight.
It also refuses when it cannot read what it judges: the plan or summary
sensor missing or not in a healthy state (computed / success), the plan
without a decisions list, the summary without config_options, a demand
window or a boolean backstop flag, or no runway slack while the battery is
below target. A slot without an action raises (exit 2). An unreadable gate
must refuse.

Usage
-----
  scripts/deploy_check.py --preflight
  scripts/deploy_check.py --wait-restart 21:05:30   # time just before the restart was issued
  scripts/deploy_check.py --before B.json --after A.json \\
      --component-dir "$HA_CONFIG/custom_components/localshift"

  --log PATH                   read the log from a file instead of the API
  --allow-removed-attr KEY     an attribute the change removed on purpose (repeatable)
  --allow-removed-entity ID    an entity the change removed on purpose (repeatable)
  --allow-config-change KEY    a config option the change alters on purpose (repeatable;
                               manual runs, see "Intended config changes")
  --allow-dw-entry-move        the change is meant to move the projected entry
                               (a different window between the dumps passes without it)
  --expect-recompile           code was copied: every compiled file must post-date the copy
                               (BUILD/build.json build_time; later restarts reuse them)
  --wait-settled SECONDS       re-fetch the after state every 20 s until settled,
                               then judge (cannot be combined with --log)
  --wait-restart TIME          wait (up to --timeout, default 900 s) until HA has gone
                               down and come back with a log that starts after this
                               time (HH:MM:SS today, or YYYY-MM-DD HH:MM:SS); take
                               the after dump only once this exits 0

Exit codes: 0 all invariants hold, 1 an invariant failed, 2 usage error,
3 not settled yet (only without --wait-settled). Exit 2 also means no verdict: the
log has no timestamped lines, or --wait-restart cannot read HA's start time.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SUMMARY = "sensor.localshift_optimizer_summary"
PLAN = "sensor.localshift_optimizer_plan_detailed"
HEALTH = "sensor.localshift_entity_health"
AUTOMATION = "switch.localshift_automation_enabled"
DRY_RUN = "switch.localshift_dry_run"
MODE = "select.localshift_optimization_mode"
POWERWALL_SOC = "sensor.my_home_percentage_charged"
# Published only while something is wrong (#1277), so gone is not lost.
TRANSIENT_ATTRIBUTES = frozenset({"battery_not_following"})
CHARGE_FORCED = "binary_sensor.localshift_charge_forced"
BATTERY_MODE = "select.localshift_battery_mode"
# Battery-mode options that mean a charge is commanded right now.
CHARGING_MODES = frozenset({"boost_charging", "grid_charging"})

SOC_TOLERANCE_PCT = 5.0
DW_ENTRY_TOLERANCE_PCT = 3.0
# The plan covers "now until the end of the forecast", so its slot count
# drifts by a few slots between two dumps taken minutes apart.
SLOT_COUNT_TOLERANCE = 12
PLAN_LINE = "Pre-charge decision"
# One plan a minute; allow a missed tick before calling the planner quiet.
PLAN_GAP_MAX = timedelta(seconds=150)
MIN_PLANS = 2
SETTLE_POLL_S = 20
RESTART_POLL_S = 3
# Distinct from argparse's 2, so a retry wrapper cannot loop on a typo.
NOT_SETTLED_EXIT = 3
# Declared intended changes for the next ship. The file ships inside the
# integration (custom_components/localshift/expected-changes.json), so it lands
# in the container with the code. The deployer runs this script from a copy in
# <config>/.deploy/localshift/tools, where the repo's layout does not exist
# (#1301), so look in both places.
EXPECTED_CHANGES_NAME = "expected-changes.json"
# A declaration is for the next ship: nothing further out than this is believed.
MAX_EXPIRY_DAYS = 30
_SCRIPT = Path(__file__).resolve()
EXPECTED_CHANGES_CANDIDATES = tuple(
    root / "custom_components" / "localshift" / EXPECTED_CHANGES_NAME
    for root in (
        # Run from the repository: <repo>/scripts/deploy_check.py.
        _SCRIPT.parent.parent,
        # Run from the deployer's tools folder: <config>/.deploy/localshift/tools/.
        *_SCRIPT.parents[3:4],
    )
)

UNAVAILABLE = {"unavailable", "unknown"}
# Issue #1254: a line's timestamp is read leniently, because HA does not promise
# a log format: optional leading "[", a space or T separator, an optional
# [.,] fraction, an optional Z / +HH:MM / +HHMM zone. No zone means host-local.
LOG_TS = re.compile(
    r"^\[?(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[.,]\d+)?"
    r"(Z|[+-]\d{2}:?\d{2})?(?=[\]\s]|$)"
)
# The logbook is read in windows of at most this long, and not past this age.
LOGBOOK_WINDOW = timedelta(hours=6)
LOGBOOK_LIMIT = timedelta(days=14)
# Start-up warnings seen on every healthy restart: (pattern, max count, seconds
# after the restart within which they are tolerated).
BENIGN_WARNINGS: list[tuple[re.Pattern, int, int]] = [
    (re.compile(r"Cannot read Tesla tariff"), 1, 60),
    (re.compile(r"invalid SOC non_positive, skipping"), 2, 60),
]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def load_dump(path: Path) -> dict[str, dict]:
    """Flatten a dump's groups into ``{entity_id: state}``."""
    data = json.loads(Path(path).read_text())
    return {e["entity_id"]: e for group in data["groups"].values() for e in group}


def _state(ents: dict[str, dict], eid: str) -> str | None:
    ent = ents.get(eid)
    return None if ent is None else ent.get("state")


def _attrs(ents: dict[str, dict], eid: str) -> dict:
    return (ents.get(eid) or {}).get("attributes") or {}


def _localshift(ents: dict[str, dict]) -> set[str]:
    return {eid for eid in ents if "localshift" in eid}


def _as_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _health_entries(ents: dict[str, dict]) -> dict[str, dict]:
    """The per-entity statuses behind the entity health sensor's count."""
    attrs = _attrs(ents, HEALTH)
    return {**(attrs.get("entities") or {}), **(attrs.get("localshift_entities") or {})}


def not_settled(before, after) -> str | None:
    """Why the after dump predates the first health tick, or None once settled.

    Until the tick the health sensor reads "0/0"; just after it, entities that
    have not produced a value yet read "unknown". Only an entity that was
    healthy in the before dump counts, so a real breakage is still judged. An
    optional entity already down, unchanged, before the restart is left out (see
    _excused): it is never going to settle, and must not hide a required
    entity's restart gap. One that moved category or status is not left out.
    """
    health = _state(after, HEALTH)
    if health == "0/0":
        return "entity health 0/0: no health tick since the restart"
    was_ok = {k for k, e in _health_entries(before).items() if e.get("status") == "ok"}
    excused = _excused(before, after)
    unhealthy = {
        k: e
        for k, e in _health_entries(after).items()
        if e.get("status") != "ok" and k not in excused
    }
    if unhealthy and all(
        e.get("status") == "unknown" and k in was_ok for k, e in unhealthy.items()
    ):
        names = sorted(e.get("entity_id") or k for k, e in unhealthy.items())
        return f"entity health {health}: unknown since the restart: {', '.join(names)}"
    return None


def _excused(before, after) -> set[str]:
    """Keys of optional entries already down, unchanged, in both dumps.

    Excused only when both dumps call the entry optional and it carries the same
    real (non-ok, non-missing) status before and after. A new entry, a category
    move or a status change is not excused. Shared by not_settled() and the
    health judgement so the two cannot drift apart.
    """
    was = _health_entries(before)
    return {
        k
        for k, e in _health_entries(after).items()
        if k in was
        and e.get("category") == "optional"
        and was[k].get("category") == "optional"
        and e.get("status") not in (None, "ok")
        and was[k].get("status") == e.get("status")
    }


def _health_counts(health: str | None) -> tuple[int, int] | None:
    """(healthy, total) from an "N/M" health state with M > 0, else None.

    "0/0" is no health tick yet, which not_settled() reports first.
    """
    healthy, sep, total = (health or "").partition("/")
    if not (sep and healthy.isdigit() and total.isdigit()) or int(total) == 0:
        return None
    return int(healthy), int(total)


def _entity_health(before, after) -> tuple[bool, str]:
    """Judge the entity health sensor of the after dump; (ok, detail).

    Only the health sensor's per-entity entries are trusted. Every entry counts
    toward the pass except an OPTIONAL one (its "category" attribute) that was
    already unhealthy, with the same status, in the before dump: nothing a ship
    does changes a dead optional feed, so it is reported, not failed. An optional
    entry that was healthy (or absent) before, or whose status changed while down,
    fails like any other. An entry that disappears is not failed here, by design
    (#1241). Missing or garbled health data fails: an unreadable gate refuses.
    """
    summary = f"{_state(before, HEALTH)} -> {_state(after, HEALTH)}"
    counts = _health_counts(_state(after, HEALTH))
    entries = _health_entries(after)
    if counts is None or not entries:
        return False, f"{summary} (health data missing or unreadable)"
    bad = {k: e for k, e in entries.items() if e.get("status") != "ok"}
    if counts != (len(entries) - len(bad), len(entries)):
        return False, f"{summary} (count disagrees with the per-entity entries)"
    excused = _excused(before, after)
    already_down = {k: e for k, e in bad.items() if k in excused}

    def label(items) -> str:
        return ", ".join(
            f"{e.get('entity_id') or k} ({e.get('status')})"
            for k, e in sorted(items.items())
        )

    broken = {k: e for k, e in bad.items() if k not in already_down}
    detail = summary
    if broken:
        detail += f"; unhealthy: {label(broken)}"
    if already_down:
        detail += f"; optional, already down before: {label(already_down)}"
    return not broken, detail


def check_entities(before, after, allow_removed: set[str]) -> list[Check]:
    lost = sorted(_localshift(before) - _localshift(after) - allow_removed)
    newly_dead = sorted(
        eid
        for eid in _localshift(after)
        if _state(after, eid) in UNAVAILABLE and _state(before, eid) not in UNAVAILABLE
    )
    return [
        Check(
            "entities present",
            not lost,
            f"lost: {', '.join(lost)}"
            if lost
            else f"{len(_localshift(after))} localshift entities",
        ),
        Check(
            "none newly unavailable", not newly_dead, ", ".join(newly_dead) or "none"
        ),
        Check("entity health", *_entity_health(before, after)),
    ]


def check_attributes(
    before,
    after,
    allow_removed: set[str],
    expected: dict[str, tuple] | None = None,
    allowed_changes: frozenset[str] = frozenset(),
    edit_evidence: str | None = None,
) -> list[Check]:
    checks = []
    for eid in (SUMMARY, PLAN):
        lost = sorted(
            set(_attrs(before, eid))
            - set(_attrs(after, eid))
            - allow_removed
            - TRANSIENT_ATTRIBUTES
        )
        checks.append(
            Check(
                f"attributes kept: {eid.split('.', 1)[1]}",
                not lost,
                f"lost: {', '.join(lost)}"
                if lost
                else f"{len(_attrs(after, eid))} keys",
            )
        )
    opts_before = _attrs(before, SUMMARY).get("config_options")
    opts_after = _attrs(after, SUMMARY).get("config_options")
    if opts_after is None or opts_before is None:
        checks.append(
            Check("config_options identical", False, "config_options missing")
        )
    else:
        checks.append(
            _config_check(
                opts_before, opts_after, expected or {}, allowed_changes, edit_evidence
            )
        )
    return checks


def dump_time(path: Path) -> datetime | None:
    """When a dump was pulled (``meta.pulled_at``), or None if it does not say."""
    try:
        value = json.loads(Path(path).read_text())["meta"]["pulled_at"]
        parsed = datetime.fromisoformat(value)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def operator_edit_evidence(
    baseline_at: datetime | None,
    restart_at: datetime | None,
    modified_at: datetime | None,
) -> str | None:
    """Describe a provable operator edit between baseline and restart, or None.

    The config entry's modified_at must fall after the baseline dump and before
    the restart. After the restart it could be a startup migration, which is
    the build's own doing and must still be judged. Any missing time: no proof.
    """
    if baseline_at is None or restart_at is None or modified_at is None:
        return None
    restart = restart_at if restart_at.tzinfo else restart_at.astimezone()
    if baseline_at < modified_at < restart:
        return (
            f"config entry modified {modified_at:%H:%M:%S}, "
            f"after the baseline {baseline_at:%H:%M:%S}"
        )
    return None


def _config_check(
    opts_before, opts_after, expected, allowed, edit_evidence: str | None = None
) -> Check:
    """Fail on any option that changed, unless the change was declared.

    A change declared in the expected-changes file passes only when both its
    old and new values match; --allow-config-change passes any change of a key.
    An undeclared change passes as informational when ``edit_evidence`` proves
    an operator edit after the baseline (#1268).
    """
    changed, ok_expected, ok_allowed, informational = [], [], [], []
    for k in sorted(set(opts_before) | set(opts_after)):
        old, new = opts_before.get(k), opts_after.get(k)
        if old == new:
            continue
        seen = f"{k} {old!r}->{new!r}"
        if k in allowed:
            ok_allowed.append(seen)
        elif expected.get(k) == (old, new):
            ok_expected.append(seen)
        elif k in expected:
            want_old, want_new = expected[k]
            changed.append(f"{seen} (declared {want_old!r}->{want_new!r})")
        elif edit_evidence:
            informational.append(seen)
        else:
            changed.append(seen)
    parts = [
        f"{label}: {', '.join(items)}"
        for label, items in (
            ("changed", changed),
            ("expected", ok_expected),
            ("allowed", ok_allowed),
            (
                f"informational, not declared ({edit_evidence})",
                informational,
            ),
        )
        if items
    ]
    return Check(
        "config_options identical", not changed, "; ".join(parts) or "identical"
    )


def expected_changes_path(component_dir: Path | None = None) -> Path:
    """The declaration file to read: the shipped copy, wherever the script runs.

    --component-dir (the deployed integration) wins when it holds the file, then
    the repo layout and the deployer's tools-folder layout.
    """
    candidates = EXPECTED_CHANGES_CANDIDATES
    if component_dir is not None:
        candidates = (Path(component_dir) / EXPECTED_CHANGES_NAME, *candidates)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def load_expected_changes(path: Path, today: date | None = None) -> dict[str, tuple]:
    """Read the declared config_options changes as ``{key: (old, new)}``.

    A missing file declares nothing. A file that does not parse raises
    ValueError, which main() turns into a usage error (exit 2) rather than a
    verdict on the build, but see main(): it ignores a bad declaration. Declared
    entries need an ``expires`` date (YYYY-MM-DD, compared with the local date of
    the host running the check, the container's) no more than MAX_EXPIRY_DAYS
    ahead: a declaration is for one ship, and one left behind must not hide a
    later change. Past that date the entries are ignored (and a note is
    printed), so the change they covered fails like any undeclared one.
    """
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:  # unreadable, or not text
        raise ValueError(f"{path}: cannot be read: {exc!r}") from exc
    try:
        data = json.loads(text)
        options = data.get("config_options", {})
        changes = {
            key: (change["old"], change["new"]) for key, change in options.items()
        }
        expires = data.get("expires")
        expiry = date.fromisoformat(expires) if changes else None
    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        raise ValueError(
            f"{path}: not a valid expected-changes file "
            '(want {"expires": "YYYY-MM-DD", '
            '"config_options": {KEY: {"old": ..., "new": ...}}}): '
            f"{exc!r}"
        ) from exc
    today = today or date.today()
    if expiry is not None and expiry > today + timedelta(days=MAX_EXPIRY_DAYS):
        raise ValueError(
            f"{path}: expires {expiry}, more than {MAX_EXPIRY_DAYS} days ahead"
        )
    if expiry is not None and expiry < today:
        print(
            f"NOTE  expected-changes.json expired {expiry}: its entries are ignored. "
            "Clear them, or set a new date if the ship is still pending."
        )
        return {}
    return changes


def check_switches(before, after) -> list[Check]:
    mode_before, mode_after = _state(before, MODE), _state(after, MODE)
    return [
        Check(
            "automation enabled",
            _state(after, AUTOMATION) == "on",
            f"{_state(after, AUTOMATION)}",
        ),
        Check(
            "dry run off", _state(after, DRY_RUN) == "off", f"{_state(after, DRY_RUN)}"
        ),
        Check(
            "optimization mode unchanged",
            mode_after is not None and mode_after == mode_before,
            f"{mode_before} -> {mode_after}",
        ),
    ]


def check_plan(
    before,
    after,
    allow_dw_entry_move: bool,
    edit_evidence: str | None = None,
) -> list[Check]:
    summary = _attrs(after, SUMMARY)
    checks = [
        Check(
            "summary state success",
            _state(after, SUMMARY) == "success",
            f"{_state(after, SUMMARY)}",
        )
    ]

    slots_before = _as_float(_attrs(before, PLAN).get("total_slots"))
    slots_after = _as_float(_attrs(after, PLAN).get("total_slots"))
    slots_ok = (
        slots_before is not None
        and slots_after is not None
        and slots_after > 0
        and abs(slots_after - slots_before) <= SLOT_COUNT_TOLERANCE
    )
    checks.append(
        Check("plan slot count", slots_ok, f"{slots_before} -> {slots_after}")
    )

    initial = _as_float(summary.get("initial_soc_pct"))
    powerwall = _as_float(_state(after, POWERWALL_SOC))
    soc_ok = (
        initial is not None
        and powerwall is not None
        and abs(initial - powerwall) <= SOC_TOLERANCE_PCT
    )
    checks.append(
        Check(
            "initial SOC matches Powerwall",
            soc_ok,
            f"planner {initial} vs Powerwall {powerwall}",
        )
    )

    dw_before = _as_float(_attrs(before, SUMMARY).get("dw_entry_soc_pct"))
    dw_after = _as_float(summary.get("dw_entry_soc_pct"))
    if allow_dw_entry_move:
        checks.append(
            Check(
                "projected DW entry",
                dw_after is not None,
                f"{dw_before} -> {dw_after} (move allowed)",
            )
        )
    elif _window_passed_between(before, after):
        # The projections refer to different windows, so they are not
        # comparable. Hold the next window to its own target instead.
        target = _as_float(summary.get("dw_entry_actual_target_pct"))
        floor = None if target is None else target - DW_ENTRY_TOLERANCE_PCT
        below = dw_after is not None and floor is not None and dw_after < floor
        detail = f"different window: before {dw_before}, after {dw_after}"
        if below:
            detail += f" (below target {target} - {DW_ENTRY_TOLERANCE_PCT})"
        checks.append(Check("projected DW entry", not below, detail))
    else:
        options_changed = _planner_options(before) != _planner_options(after)
        checks.append(
            _same_window_dw_entry(dw_before, dw_after, edit_evidence, options_changed)
        )
    return checks


# config_options keys that cannot explain a DW entry move: comparison_mode only
# gates the shadow comparison, and ha_timezone is not an operator edit.
NON_PLANNER_OPTION_KEYS = frozenset({"comparison_mode", "ha_timezone"})


def _planner_options(ents) -> dict:
    options = _attrs(ents, SUMMARY).get("config_options") or {}
    return {k: v for k, v in options.items() if k not in NON_PLANNER_OPTION_KEYS}


def _same_window_dw_entry(
    dw_before, dw_after, edit_evidence, options_changed: bool = False
) -> Check:
    """Same window: fail only on a drop beyond the tolerance (#1268).

    A rise is never a failure. A drop beyond the tolerance is informational,
    not a failure, only when ``edit_evidence`` proves an edit after the baseline
    AND the planner's config_options differ between the dumps (``options_changed``):
    an edit the planner does not read cannot explain a drop.
    """
    name = "projected DW entry"
    # Both null is legitimate: no demand window left in the horizon.
    if dw_before is None and dw_after is None:
        return Check(name, True, f"{dw_before} -> {dw_after}")
    if dw_before is None or dw_after is None:
        return Check(name, False, f"{dw_before} -> {dw_after}")
    detail = f"{dw_before} -> {dw_after}"
    drop = dw_before - dw_after
    if drop <= 0:
        if -drop > DW_ENTRY_TOLERANCE_PCT:
            detail += " (rise, informational)"
        return Check(name, True, detail)
    if drop <= DW_ENTRY_TOLERANCE_PCT:
        return Check(name, True, detail)
    if edit_evidence and options_changed:
        return Check(
            name,
            True,
            f"{detail} (drop, informational: a planner option changed; {edit_evidence})",
        )
    return Check(name, False, f"{detail} (drop beyond {DW_ENTRY_TOLERANCE_PCT})")


def _entry_time(value) -> datetime | None:
    """An ISO timestamp with an offset, or None when it is not one."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def _window_passed_between(before, after) -> bool:
    """Did a demand window entry happen between the two dumps?

    The dumps then project different windows. Anything unparseable or missing
    counts as no: the plain comparison applies.
    """
    at_before = _entry_time(_attrs(before, SUMMARY).get("dw_entry_actual_at"))
    at_after = _entry_time(_attrs(after, SUMMARY).get("dw_entry_actual_at"))
    return at_before is not None and at_after is not None and at_after > at_before


def _log_time(line: str) -> datetime | None:
    """A line's time as naive host-local time (a zone is converted exactly).

    Naive local time loses the repeated hour when clocks go back (DST fall-back
    fold); a restart inside that hour is read as the earlier of the two, which
    only ever errs towards "not yet restarted".
    """
    m = LOG_TS.match(line)
    if not m:
        return None
    ts = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S")
    if m.group(3) is None:
        return ts
    zone = m.group(3)
    if zone == "Z":
        offset = timedelta(0)
    else:
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        offset = sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return ts.replace(tzinfo=timezone(offset)).astimezone().replace(tzinfo=None)


def _records(lines: list[str]):
    """Group the log into ``(timestamp, header, continuation lines)`` records."""
    record = None
    for line in lines:
        ts = _log_time(line)
        if ts is not None:
            if record:
                yield record
            record = (ts, line, [])
        elif record:
            record[2].append(line)
    if record:
        yield record


def _is_error(header: str, body: list[str]) -> bool:
    if "localshift" in header and (" ERROR " in header or "Traceback" in header):
        return True
    # Another component's error whose traceback runs through our code.
    return any("custom_components/localshift" in line for line in body)


class _WarningTally:
    """Counts localshift warnings that fall outside the known start-up set."""

    def __init__(self, restart: datetime):
        self.restart = restart
        self.seen = [0] * len(BENIGN_WARNINGS)
        self.unexpected: list[str] = []

    def add(self, ts: datetime, header: str) -> None:
        for i, (pat, limit, window) in enumerate(BENIGN_WARNINGS):
            if pat.search(header):
                self.seen[i] += 1
                if self.seen[i] <= limit and ts - self.restart <= timedelta(
                    seconds=window
                ):
                    return
                break
        self.unexpected.append(header.strip())


def _planner_check(plan_times: list[datetime], now: datetime) -> Check:
    if len(plan_times) < MIN_PLANS:
        return Check(
            "planner running",
            False,
            f"{len(plan_times)} plans since restart, need {MIN_PLANS}",
        )
    last_gap = plan_times[-1] - plan_times[-2]
    age = now - plan_times[-1]
    return Check(
        "planner running",
        last_gap <= PLAN_GAP_MAX and age <= PLAN_GAP_MAX,
        f"{len(plan_times)} plans, last gap {int(last_gap.total_seconds())}s, "
        f"last plan {int(age.total_seconds())}s ago",
    )


def check_log(lines: list[str], now: datetime) -> tuple[list[Check], datetime | None]:
    """Check the log written since the restart. ``now`` is local wall time."""
    records = list(_records(lines))
    if not records:
        # No verdict, not a FAIL: an empty log is what a restart or a changed
        # line format looks like, and neither says the change is bad.
        raise StartTimeUnknown("cannot tell: the log has no timestamped lines")
    restart = records[0][0]

    errors, plan_times, warnings = [], [], _WarningTally(restart)
    for ts, header, body in records:
        if _is_error(header, body):
            errors.append(header.strip())
        elif " WARNING " in header and "custom_components.localshift" in header:
            warnings.add(ts, header)
        elif PLAN_LINE in header and "localshift" in header:
            plan_times.append(ts)

    unexpected = warnings.unexpected
    return [
        Check(
            "no localshift errors",
            not errors,
            f"{len(errors)}: {errors[0][:140]}" if errors else "none",
        ),
        # Reported, not failed: a live bug under investigation can legitimately
        # warn. The caller compares the count before and after.
        Check(
            "localshift warnings (informational)",
            True,
            f"{len(unexpected)} beyond the known start-up set"
            + (f"; first: {unexpected[0][:120]}" if unexpected else ""),
        ),
        _planner_check(plan_times, now),
    ], restart


def _swap_time(component_dir: Path) -> float | None:
    """When the deployer copied the files: the build stamp's ``build_time``."""
    try:
        stamp = json.loads((component_dir / "BUILD" / "build.json").read_text())
        built = datetime.fromisoformat(str(stamp["build_time"]).replace("Z", "+00:00"))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if built.tzinfo is None:
        built = built.replace(tzinfo=timezone.utc)
    return built.timestamp()


def check_compiled(
    component_dir: Path, restart: datetime, expect_recompile: bool
) -> Check:
    """Compiled files must not be older than their source; after a copy they
    must also post-date the copy, which proves the new code was loaded.

    Measured against the copy, not the latest restart: Python reuses a valid
    ``.pyc`` at later restarts, so a check run after one is still healthy. With
    no build stamp the copy time is unknown, and the older-than-source test
    (which a restart cannot defeat) is the whole check; the detail says so.
    A restart older than the copy means nothing has loaded the new code."""
    swap = _swap_time(component_dir) if expect_recompile else None
    if swap is not None and restart.timestamp() < swap - 60:
        # ``restart`` is naive local time (the log's), ``swap`` an absolute UTC
        # instant: both are epoch seconds here, so they compare correctly.
        return Check(
            "compiled files",
            False,
            "no restart since the copy: the new code has not been loaded",
        )
    stale, old, count = [], [], 0
    for src in component_dir.rglob("*.py"):
        compiled = list((src.parent / "__pycache__").glob(f"{src.stem}.cpython-*.pyc"))
        if not compiled:
            continue  # never imported
        count += 1
        newest = max(p.stat().st_mtime for p in compiled)
        if newest < src.stat().st_mtime:
            stale.append(src.name)
        if swap is not None and newest < swap - 60:
            old.append(src.name)
    if count == 0:
        return Check("compiled files", False, f"none found under {component_dir}")
    if stale:
        return Check(
            "compiled files", False, f"older than source: {', '.join(stale[:5])}"
        )
    if old:
        return Check(
            "compiled files",
            False,
            f"{len(old)} pre-date the copy: {', '.join(old[:5])}",
        )
    if expect_recompile and swap is None:
        return Check(
            "compiled files",
            True,
            f"{count} current; no build stamp: copy time unchecked",
        )
    return Check("compiled files", True, f"{count} current")


RESTART_CLEAR_MIN = 30
# A restart this close before the demand window starts can run into the
# window-entry capture, whatever the battery level.
DW_START_BUFFER_MIN = 10
DEFAULT_DW = ("15:00", "21:00")


def _hhmm(value, default: str) -> str:
    return str(value)[:5] if value else default


# The only states that mean a fresh, valid plan (sensors/optimizer.py): the plan
# sensor publishes computed/error/disabled and the summary sensor
# success/failed/disabled. Anything else, a rename included, refuses.
PLAN_OK_STATES = ("computed",)
SUMMARY_OK_STATES = ("success",)


def _unreadable(ents: dict[str, dict]) -> list[str]:
    """What the pre-flight cannot read; an unreadable gate must refuse.

    A missing entity, a state that is not one of the healthy ones, a plan whose
    ``decisions`` is not a list (an empty list is a valid plan), a summary
    without ``config_options``, the demand window or a boolean backstop flag
    all mean the checks below would pass blind.
    """
    problems = []
    for label, eid, ok_states in (
        ("plan", PLAN, PLAN_OK_STATES),
        ("summary", SUMMARY, SUMMARY_OK_STATES),
    ):
        state = _state(ents, eid)
        if state is None:
            problems.append(f"{label} entity {eid} is missing")
        elif state not in ok_states:
            problems.append(
                f"{label} entity {eid} is {state!r}, not {'/'.join(ok_states)}"
            )
    if not isinstance(_attrs(ents, PLAN).get("decisions"), list):
        problems.append("plan has no decisions list")
    summary = _attrs(ents, SUMMARY)
    opts = summary.get("config_options")
    if not isinstance(opts, dict):
        problems.append("summary has no config_options attribute")
    else:
        for key in ("demand_window_start", "demand_window_end"):
            if not opts.get(key):
                problems.append(f"config_options has no {key}")
    if not isinstance(summary.get("precharge_backstop_active"), bool):
        problems.append("summary has no boolean precharge_backstop_active")
    return problems


def charge_commanded_now(ents: dict[str, dict]) -> Check:
    """Is a charge commanded right now? The plan's slots cannot say (#1365).

    FAIL when the forced-charge sensor is on or the battery-mode select shows a
    charging mode. A missing or unavailable entity reads as unknown and passes,
    so an install without them is not blocked.
    """
    active = []
    unknown = []
    for eid, is_charging in (
        (CHARGE_FORCED, lambda v: v == "on"),
        (BATTERY_MODE, lambda v: v in CHARGING_MODES),
    ):
        value = _state(ents, eid)
        if value is None or value in ("unknown", "unavailable"):
            unknown.append(eid)
        elif is_charging(value):
            active.append(f"{eid}={value}")
    if active:
        return Check("no charge commanded now", False, "; ".join(active))
    detail = "none"
    if unknown:
        detail = f"unknown ({', '.join(unknown)} not readable)"
    return Check("no charge commanded now", True, detail)


def preflight(ents: dict[str, dict], now: datetime) -> list[Check]:
    """Is it safe to restart now? ``now`` must be timezone-aware local time."""
    unreadable = _unreadable(ents)
    summary = _attrs(ents, SUMMARY)
    opts = summary.get("config_options") or {}
    start = _hhmm(opts.get("demand_window_start"), DEFAULT_DW[0])
    end = _hhmm(opts.get("demand_window_end"), DEFAULT_DW[1])
    clock = now.strftime("%H:%M")
    in_dw = start <= clock < end
    start_at = now.replace(
        hour=int(start[:2]), minute=int(start[3:5]), second=0, microsecond=0
    )
    until_start = (start_at - now).total_seconds() / 60.0
    near_start = 0.0 < until_start < DW_START_BUFFER_MIN

    horizon = now + timedelta(minutes=RESTART_CLEAR_MIN)
    charging = []
    # Indexing, not .get: a renamed slot field must raise (exit 2), not skip.
    for slot in _attrs(ents, PLAN).get("decisions") or []:
        begins = datetime.fromisoformat(slot["timestamp_iso"])
        ends = begins + timedelta(minutes=slot.get("slot_interval_minutes") or 5)
        if "charge" in slot["action"] and ends > now and begins < horizon:
            charging.append(begins.strftime("%H:%M"))

    slack = _as_float(summary.get("precharge_runway_slack_min"))
    backstop = bool(summary.get("precharge_backstop_active"))
    soc = _as_float(summary.get("initial_soc_pct"))
    target = _as_float(opts.get("battery_target"))
    # At or above target the slack is pure time to the window, which protects
    # nothing: the demand-window check already covers it. Unknown SOC or
    # target keeps the check, and an unreadable slack then refuses: unknown
    # runway close to a pre-charge is the risky case.
    no_precharge = soc is not None and target is not None and soc >= target
    runway_ok = no_precharge or (slack is not None and slack > RESTART_CLEAR_MIN)
    runway_detail = (
        f"skipped: SOC {soc} at or above target {target}"
        if no_precharge
        else "precharge_runway_slack_min could not be read"
        if slack is None
        else f"{slack} min"
    )
    return [
        Check(
            "plan and summary readable",
            not unreadable,
            "; ".join(unreadable) if unreadable else "ok",
        ),
        Check("outside the demand window", not in_dw, f"{clock}, window {start}-{end}"),
        Check(
            f"over {DW_START_BUFFER_MIN} min before the demand window",
            not near_start,
            f"window starts in {until_start:.0f} min" if near_start else "clear",
        ),
        Check(
            f"no grid charge within {RESTART_CLEAR_MIN} min",
            not charging,
            f"charge slots at {', '.join(charging)}" if charging else "none",
        ),
        charge_commanded_now(ents),
        Check("backstop not active", not backstop, f"active={backstop}"),
        Check(
            f"runway slack over {RESTART_CLEAR_MIN} min",
            runway_ok,
            runway_detail,
        ),
    ]


def run_checks(
    before,
    after,
    log_lines,
    now,
    *,
    component_dir=None,
    allow_removed_attrs=frozenset(),
    allow_removed_entities=frozenset(),
    allow_dw_entry_move=False,
    expect_recompile=False,
    expected_config=None,
    allow_config_changes=frozenset(),
    baseline_at=None,
    config_modified_at=None,
) -> list[Check]:
    log_checks, restart = check_log(log_lines, now)
    edit_evidence = operator_edit_evidence(baseline_at, restart, config_modified_at)
    checks = check_entities(before, after, set(allow_removed_entities))
    checks += check_attributes(
        before,
        after,
        set(allow_removed_attrs),
        expected_config,
        frozenset(allow_config_changes),
        edit_evidence,
    )
    checks += check_switches(before, after)
    checks += check_plan(before, after, allow_dw_entry_move, edit_evidence)
    checks += log_checks
    if component_dir is not None and restart is not None:
        checks.append(check_compiled(Path(component_dir), restart, expect_recompile))
    return checks


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    lines = [
        f"{'PASS' if c.ok else 'FAIL'}  {c.name:<{width}}  {c.detail}" for c in checks
    ]
    failed = sum(not c.ok for c in checks)
    lines.append("")
    lines.append(
        f"{len(checks) - failed}/{len(checks)} passed"
        + (f", {failed} FAILED" if failed else "")
    )
    return "\n".join(lines)


def fetch_live_log() -> list[str]:
    """Read the current log over the API, with ha_entity_dump's credentials."""
    import types
    import urllib.request

    sys.path.insert(0, str(Path(__file__).parent))
    from ha_entity_dump import resolve_credentials

    url, token = resolve_credentials(types.SimpleNamespace(url=None, token=None))
    req = urllib.request.Request(
        f"{url}/api/error_log", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode(errors="replace").splitlines()


def fetch_live_states() -> dict[str, dict]:
    """The after state over the API, filtered to the groups a dump keeps."""
    import types
    import urllib.request

    sys.path.insert(0, str(Path(__file__).parent))
    from ha_entity_dump import bucket, resolve_credentials

    url, token = resolve_credentials(types.SimpleNamespace(url=None, token=None))
    req = urllib.request.Request(
        f"{url}/api/states", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        states = json.loads(resp.read().decode())
    return {s["entity_id"]: s for s in states if bucket(s["entity_id"])}


def fetch_config_entry_modified(domain: str = "localshift") -> datetime | None:
    """When the integration's config entry was last modified, or None.

    A read-only GET of /api/config/config_entries/entry (modified_at is epoch
    seconds). Any failure or a missing field reads as no proof: None.
    """
    import types
    import urllib.request

    sys.path.insert(0, str(Path(__file__).parent))
    from ha_entity_dump import resolve_credentials

    try:
        url, token = resolve_credentials(types.SimpleNamespace(url=None, token=None))
        req = urllib.request.Request(
            f"{url}/api/config/config_entries/entry?domain={domain}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            entries = json.loads(resp.read().decode())
        stamps = [float(e["modified_at"]) for e in entries]
    except (Exception, SystemExit):  # noqa: BLE001 - no timestamp means no proof
        # resolve_credentials exits when there are no credentials.
        return None
    return datetime.fromtimestamp(max(stamps)).astimezone() if stamps else None


def _api_up(urlopen=None) -> bool:
    """True once HA reports RUNNING; any error, other status or state is down.

    The HTTP server answers early in start-up, before custom integrations
    load, so a 200 alone does not mean LocalShift's entities exist yet.
    """
    import types
    import urllib.request

    sys.path.insert(0, str(Path(__file__).parent))
    from ha_entity_dump import resolve_credentials

    url, token = resolve_credentials(types.SimpleNamespace(url=None, token=None))
    req = urllib.request.Request(
        f"{url}/api/config", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with (urlopen or urllib.request.urlopen)(req, timeout=10) as resp:
            return json.loads(resp.read().decode()).get("state") == "RUNNING"
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _log_restart_time(lines: list[str]) -> datetime | None:
    """The log is truncated at every restart: its first timestamp is the start."""
    return next((t for line in lines if (t := _log_time(line))), None)


class StartTimeUnknown(Exception):
    """Neither the logbook nor the log says when HA started: no verdict."""


def _ha_credentials() -> tuple[str, str]:
    import types

    sys.path.insert(0, str(Path(__file__).parent))
    from ha_entity_dump import resolve_credentials

    return resolve_credentials(types.SimpleNamespace(url=None, token=None))


def fetch_live_logbook(start: datetime, end: datetime) -> list[dict]:
    """The logbook between two aware times (needs no admin token)."""
    import urllib.parse
    import urllib.request

    url, token = _ha_credentials()
    req = urllib.request.Request(
        f"{url}/api/logbook/{start.isoformat()}"
        f"?end_time={urllib.parse.quote(end.isoformat(), safe='')}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def _logbook_started_since(epoch: datetime, now: datetime, fetch_logbook):
    """True if the logbook shows HA started at or after ``epoch``; False if it
    is recording (shows other entries after ``epoch``) but no start; else None.

    Read in windows of at most LOGBOOK_WINDOW, newest first, stopping at a hit.
    An epoch older than LOGBOOK_LIMIT is not read from the logbook.
    """
    if now - epoch > LOGBOOK_LIMIT:
        return None
    recording = False
    end = now
    while end > epoch:
        start = max(end - LOGBOOK_WINDOW, epoch)
        try:
            entries = fetch_logbook(start, end)
        except (OSError, ValueError, http.client.HTTPException):
            return None
        if not isinstance(entries, list):
            return None
        for entry in entries:
            try:
                when = datetime.fromisoformat(entry["when"])
            except (KeyError, TypeError, ValueError):
                continue
            if when.tzinfo is None:
                when = when.astimezone()
            if when < epoch:
                continue
            if entry.get("domain") == "homeassistant" and (
                entry.get("message") == "started"
            ):
                return True
            recording = True
        end = start
    return False if recording else None


def ha_started_since(
    epoch: datetime, now: datetime, *, fetch_logbook=None, fetch_log=None
) -> bool | None:
    """Did HA start at or after ``epoch``? None means cannot tell (never a FAIL).

    The logbook decides. A logbook "no" holds only if it does not disagree with
    the log; with no usable logbook the log's first timestamp stands in.
    """
    fetch_logbook = fetch_logbook or fetch_live_logbook
    fetch_log = fetch_log or fetch_live_log
    epoch = epoch.astimezone()  # naive means host-local
    now = now.astimezone()
    verdict = _logbook_started_since(epoch, now, fetch_logbook)
    if verdict is True:
        return True
    try:
        logged = _log_restart_time(fetch_log())
    except (OSError, ValueError, http.client.HTTPException):
        logged = None
    logged_after = None if logged is None else logged.astimezone() >= epoch
    if verdict is False:
        return None if logged_after else False
    return logged_after


def restart_issued_at(value: str, now: datetime) -> datetime:
    """Parse the restart time: "YYYY-MM-DD HH:MM:SS", or "HH:MM:SS" meaning today.

    A time later than now is refused rather than guessed at: read as
    yesterday it would let the still-running old process pass at once.
    Across midnight, pass the full date.
    """
    try:
        started = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        started = datetime.combine(
            now.date(), datetime.strptime(value, "%H:%M:%S").time()
        )
    if started > now:
        raise ValueError(f"restart time {value} is in the future")
    return started


def wait_restart(
    started: datetime,
    timeout_s: float,
    *,
    up=None,
    fetch_log=None,
    fetch_logbook=None,
    sleep=time.sleep,
    clock=time.monotonic,
) -> str | None:
    """Wait for HA to go down and come back after a restart issued at ``started``.

    A snapshot taken while HA is shutting down reads every entity as missing,
    and one taken just before the restart lands judging the old process. So
    this waits for HA to stop reporting RUNNING, then to report it again, and
    then requires HA's start time (``ha_started_since``: the logbook first, the
    log's first timestamp as the fallback) to be no earlier than ``started``. A
    restart fast enough to be missed between polls still passes on that alone.
    Returns None when restarted, else why not. Raises StartTimeUnknown when HA
    came back but its start time could never be read: no verdict, not a FAIL.
    """
    up = up or _api_up
    deadline = clock() + timeout_s
    seen_down = definite_no = inconclusive = False
    while clock() < deadline:
        if not up():
            if not seen_down:
                # Polls before the API went down read the old process.
                definite_no = inconclusive = False
            seen_down = True
        else:
            restarted = ha_started_since(
                started,
                datetime.now(),
                fetch_logbook=fetch_logbook,
                fetch_log=fetch_log,
            )
            if restarted:
                return None
            if restarted is None:
                inconclusive = True
            else:
                definite_no = True
        sleep(RESTART_POLL_S)
    if inconclusive and not definite_no:
        raise StartTimeUnknown(
            f"cannot tell when HA started (logbook and log both unreadable "
            f"or disagreeing) within {timeout_s:.0f} s"
        )
    return f"no restart after {started:%H:%M:%S} within {timeout_s:.0f} s" + (
        " (API went down but the log never showed a new start)" if seen_down else ""
    )


def wait_settled(
    before, after, timeout_s, *, fetch=None, sleep=time.sleep, clock=time.monotonic
):
    """Re-fetch the after state every SETTLE_POLL_S until settled or timed out."""
    fetch = fetch or fetch_live_states
    deadline = clock() + timeout_s
    while (reason := not_settled(before, after)) and clock() < deadline:
        print(f"waiting: {reason}", file=sys.stderr)
        sleep(min(SETTLE_POLL_S, max(0.0, deadline - clock())))
        try:
            after = fetch()
        except (OSError, ValueError) as exc:  # HA still coming up
            print(f"waiting: fetch failed: {exc}", file=sys.stderr)
    return after


def _judge(before, after, args, expected_config, baseline_at=None) -> int:
    """Run every check and print the table: 0 pass, 1 a check failed, 2 no verdict."""
    log_lines = (
        args.log.read_text(errors="replace").splitlines()
        if args.log
        else fetch_live_log()
    )
    try:
        checks = run_checks(
            before,
            after,
            log_lines,
            datetime.now(),
            component_dir=args.component_dir,
            allow_removed_attrs=frozenset(args.allow_removed_attr),
            allow_removed_entities=frozenset(args.allow_removed_entity),
            allow_dw_entry_move=args.allow_dw_entry_move,
            expect_recompile=args.expect_recompile,
            expected_config=expected_config,
            allow_config_changes=frozenset(args.allow_config_change),
            baseline_at=baseline_at,
            config_modified_at=fetch_config_entry_modified(),
        )
    except StartTimeUnknown as exc:
        print(str(exc))
        return 2
    print(render(checks))
    return 0 if all(c.ok for c in checks) else 1


def _run_wait_restart(ap: argparse.ArgumentParser, value: str, timeout: float) -> int:
    """Run --wait-restart: 0 restarted, 1 not restarted, 2 cannot tell."""
    try:
        started = restart_issued_at(value, datetime.now())
    except ValueError as exc:
        ap.error(str(exc))
    try:
        reason = wait_restart(started, timeout)
    except StartTimeUnknown as exc:
        print(str(exc))
        return 2
    print(
        reason
        or f"restarted: HA came back with a log starting after {started:%H:%M:%S}"
    )
    return 0 if reason is None else 1


def main(argv=None) -> int:
    """Exit 0 pass, 1 a check failed, 2 an error: no verdict was reached."""
    try:
        return _main(argv)
    except Exception as exc:  # noqa: BLE001 - any crash must read as exit 2
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--before", type=Path)
    ap.add_argument("--after", type=Path)
    ap.add_argument("--log", type=Path)
    ap.add_argument("--component-dir", type=Path)
    ap.add_argument("--allow-removed-attr", action="append", default=[])
    ap.add_argument("--allow-removed-entity", action="append", default=[])
    ap.add_argument("--allow-config-change", action="append", default=[])
    ap.add_argument("--allow-dw-entry-move", action="store_true")
    ap.add_argument("--expect-recompile", action="store_true")
    ap.add_argument("--wait-settled", type=float, metavar="SECONDS")
    ap.add_argument("--wait-restart", metavar="HH:MM:SS")
    ap.add_argument("--timeout", type=float, default=900.0)
    args = ap.parse_args(argv)
    if args.wait_restart:
        return _run_wait_restart(ap, args.wait_restart, args.timeout)
    if args.preflight:
        checks = preflight(fetch_live_states(), datetime.now().astimezone())
        print(render(checks))
        return 0 if all(c.ok for c in checks) else 1
    if args.before is None or args.after is None:
        ap.error("--before and --after are required unless --preflight")
    if args.wait_settled is not None and args.log is not None:
        # The wait moves "now" past the end of a captured log file, so the
        # planner would look stopped; the API log is read after the wait.
        ap.error("--wait-settled reads the log over the API; drop --log")

    try:
        expected_config = load_expected_changes(
            expected_changes_path(args.component_dir)
        )
    except ValueError as exc:
        # A bad declaration declares nothing. Exit 2 would hold the ship, and
        # the commit that fixes the file could not ship while it is held; an
        # ordinary PASS or FAIL does not (#1301).
        print(f"NOTE  ignoring expected-changes.json, it declares nothing: {exc}")
        expected_config = {}

    before, after = load_dump(args.before), load_dump(args.after)
    if args.wait_settled is not None:
        after = wait_settled(before, after, args.wait_settled)
        if reason := not_settled(before, after):
            print(
                f"Still not settled after {args.wait_settled:.0f} s, judging anyway: {reason}"
            )
    elif reason := not_settled(before, after):
        print(f"NOT SETTLED: re-run later\n  {reason}")
        return NOT_SETTLED_EXIT

    return _judge(before, after, args, expected_config, dump_time(args.before))


if __name__ == "__main__":
    sys.exit(main())
