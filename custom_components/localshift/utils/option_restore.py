"""Undo a failed write's option changes without clobbering later ones (#1294)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_ABSENT = object()


def restore_unchanged(
    current: Mapping[str, Any],
    previous: Mapping[str, Any],
    set_by_action: Mapping[str, Any],
) -> dict[str, Any]:
    """``current`` options with each key this action set put back, if still ours.

    A key goes back to its ``previous`` value (or is removed if it had none)
    only while it still holds the value the action set. A key something else
    changed while the write was in flight, a later pick, the user flipping the
    switch, an option edit, is left as it now stands.
    """
    restored = dict(current)
    for key, mine in set_by_action.items():
        if restored.get(key, _ABSENT) != mine:
            continue
        before = previous.get(key, _ABSENT)
        if before is _ABSENT:
            del restored[key]
        else:
            restored[key] = before
    return restored
