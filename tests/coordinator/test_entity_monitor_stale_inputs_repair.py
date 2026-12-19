"""Repair issue for stopped battery inputs (#1347)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from custom_components.localshift.const import (
    CONF_TESLEMETRY_BACKUP_RESERVE,
    CONF_TESLEMETRY_BATTERY_POWER,
    CONF_TESLEMETRY_SOC,
    DOMAIN,
)
from custom_components.localshift.coordinator.entity_monitor import (
    STALE_INPUTS_ISSUE_ID,
    EntityMonitor,
)

_IR = "custom_components.localshift.coordinator.entity_monitor.ir"


def _health(**status: str) -> dict[str, dict[str, str]]:
    return {key: {"status": value} for key, value in status.items()}


def _monitor(*, grace: bool = False) -> EntityMonitor:
    coordinator = MagicMock()
    coordinator._is_in_startup_grace.return_value = grace
    return EntityMonitor(coordinator)


class TestStaleInputsRepair:
    """The issue is raised once, cleared once, and not during startup grace."""

    def test_raised_when_a_battery_input_goes_stale(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(_health(**{CONF_TESLEMETRY_SOC: "stale"}))

        ir.async_create_issue.assert_called_once()
        args, kwargs = ir.async_create_issue.call_args
        assert args[1:3] == (DOMAIN, STALE_INPUTS_ISSUE_ID)
        assert kwargs["translation_key"] == STALE_INPUTS_ISSUE_ID
        assert kwargs["translation_placeholders"] == {
            "inputs": "battery state of charge"
        }
        assert kwargs["is_fixable"] is False

    def test_not_raised_again_on_later_ticks(self) -> None:
        monitor = _monitor()
        health = _health(**{CONF_TESLEMETRY_SOC: "stale"})
        with patch(_IR) as ir:
            for _ in range(5):
                monitor._sync_stale_inputs_repair(health)

        assert ir.async_create_issue.call_count == 1
        ir.async_delete_issue.assert_not_called()

    def test_deleted_once_when_the_inputs_recover(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(_health(**{CONF_TESLEMETRY_SOC: "stale"}))
            for _ in range(3):
                monitor._sync_stale_inputs_repair(
                    _health(**{CONF_TESLEMETRY_SOC: "healthy"})
                )

        ir.async_delete_issue.assert_called_once()
        assert ir.async_delete_issue.call_args.args[1:] == (
            DOMAIN,
            STALE_INPUTS_ISSUE_ID,
        )

    def test_never_raised_for_a_healthy_system(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(
                _health(**{CONF_TESLEMETRY_SOC: "healthy"})
            )

        ir.async_create_issue.assert_not_called()
        # First sync reconciles any issue an earlier instance left behind.
        ir.async_delete_issue.assert_called_once()

    def test_silent_reserve_does_not_raise_it(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(
                _health(**{CONF_TESLEMETRY_BACKUP_RESERVE: "stale"})
            )

        ir.async_create_issue.assert_not_called()

    def test_not_raised_during_startup_grace(self) -> None:
        monitor = _monitor(grace=True)
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(_health(**{CONF_TESLEMETRY_SOC: "stale"}))

        ir.async_create_issue.assert_not_called()

    def test_updated_when_the_set_of_stale_inputs_changes(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(_health(**{CONF_TESLEMETRY_SOC: "stale"}))
            monitor._sync_stale_inputs_repair(
                _health(**{
                    CONF_TESLEMETRY_SOC: "stale",
                    CONF_TESLEMETRY_BATTERY_POWER: "stale",
                })
            )

        assert ir.async_create_issue.call_count == 2
        assert ir.async_create_issue.call_args.kwargs["translation_placeholders"] == {
            "inputs": "battery power, battery state of charge"
        }


class TestRepairOutlivesNothing:
    """An issue left by an earlier instance or an unloaded entry is removed."""

    def test_unload_deletes_a_raised_issue(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(_health(**{CONF_TESLEMETRY_SOC: "stale"}))
            monitor.clear_stale_inputs_repair()

        ir.async_delete_issue.assert_called_once()
        assert ir.async_delete_issue.call_args.args[1:] == (
            DOMAIN,
            STALE_INPUTS_ISSUE_ID,
        )

    def test_fresh_monitor_deletes_a_preexisting_issue_on_first_tick(self) -> None:
        monitor = _monitor()
        with patch(_IR) as ir:
            monitor._sync_stale_inputs_repair(
                _health(**{CONF_TESLEMETRY_SOC: "healthy"})
            )
            monitor._sync_stale_inputs_repair(
                _health(**{CONF_TESLEMETRY_SOC: "healthy"})
            )

        ir.async_delete_issue.assert_called_once()
        ir.async_create_issue.assert_not_called()
