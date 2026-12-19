"""Config flow entry point.

Home Assistant (and hassfest) require the config flow to be defined in
``config_flow.py``. The implementation lives in the ``flow`` package; this
module re-exports it.
"""

from __future__ import annotations

from .flow import LocalShiftConfigFlow, LocalShiftOptionsFlow

__all__ = ["LocalShiftConfigFlow", "LocalShiftOptionsFlow"]
