from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util

from .base import LocalShiftSensorBase

if TYPE_CHECKING:
    pass


def _resolve_optional(
    summary: dict[str, Any], data: Any, key: str, default: Any
) -> Any:
    """Read ``key`` from the optimizer summary, falling back to coordinator data.

    Optional telemetry only. A key present in the summary but null (the engine ran
    and had nothing to report) wins over the fallback only when the summary carries
    it at all; otherwise the coordinator attribute is tried, and ``default`` is
    returned when neither source has it. Keeps the sensor inert on an older engine
    that publishes neither, rather than raising.
    """
    if key in summary:
        return summary[key]
    return getattr(data, key, default)


class OptimizerPlanDetailedSensor(LocalShiftSensorBase):
    _attr_unique_id = "localshift_optimizer_plan_detailed"
    _attr_name = "Optimizer Plan Detailed"
    _attr_icon = "mdi:format-list-bulleted"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Issue #1283: computed_at and solar_confidence_avg move on every solve and
    # made each write a new attribute row. The state row's own timestamp says
    # when; the optimizer summary still records solar_confidence_avg.
    _unrecorded_attributes = frozenset({
        "decisions",
        "computed_at",
        "solar_confidence_avg",
    })

    def _update_from_coordinator(self) -> None:
        summary = self.coordinator.data.optimizer_summary or {}
        if not summary or not summary.get("enabled", False):
            self._attr_native_value = "disabled"
        elif not summary.get("success", False):
            self._attr_native_value = "error"
        else:
            self._attr_native_value = "computed"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data
        decisions = d.optimizer_decisions or []
        summary = d.optimizer_summary or {}
        from custom_components.localshift.forecast.analysis_resolver import (
            ConfidenceResolver,
        )

        resolver = ConfidenceResolver(
            getattr(d, "solcast_analysis_today", None),
            getattr(d, "solcast_analysis_tomorrow", None),
            absent_confidence=getattr(d, "solar_absent_confidence", 1.0),
        )
        now = dt_util.now()
        confidences = [
            resolver.get_confidence(now + timedelta(hours=i)) for i in range(24)
        ]
        avg_confidence = sum(confidences) / len(confidences) if confidences else 1.0

        return {
            "enabled": summary.get("enabled", False),
            "success": summary.get("success", False),
            "error_message": summary.get("error_message"),
            "decisions": decisions,
            "total_slots": len(decisions),
            "forecast_horizon_hours": d.forecast_horizon_hours,
            "computed_at": summary.get("cycle_timestamp_iso")
            or summary.get("computed_at"),
            "solar_confidence_avg": avg_confidence,
            "solar_confidence_regime": (
                "high"
                if avg_confidence >= 0.7
                else "medium"
                if avg_confidence >= 0.4
                else "low"
            ),
            "solar_blend_applied": avg_confidence < 1.0,
        }

    @property
    def icon(self) -> str:
        status = self._attr_native_value
        if status == "computed":
            return "mdi:format-list-bulleted"
        elif status == "error":
            return "mdi:alert-circle-outline"
        else:
            return "mdi:minus-circle-outline"


class OptimizerSummarySensor(LocalShiftSensorBase):
    _attr_unique_id = "localshift_optimizer_summary"
    _attr_name = "Optimizer Summary"
    _attr_icon = "mdi:chart-box-outline"
    # Issue #1283: config_options is the largest single attribute (about a
    # quarter of the payload) and only repeats the settings; cycle_id and
    # solve_time_seconds are per-solve bookkeeping. computed_at stays recorded:
    # it is the only history of a stalled solve. So does the plan and decision
    # telemetry (tesla_hold_*, boost_solar_only, slot0_price and so on), whose
    # history is what explains a past decision.
    _unrecorded_attributes = frozenset({
        "config_options",
        "cycle_id",
        "solve_time_seconds",
    })

    def _update_from_coordinator(self) -> None:
        summary = self.coordinator.data.optimizer_summary or {}
        if not summary or not summary.get("enabled", False):
            self._attr_native_value = "disabled"
        elif summary.get("success", False):
            self._attr_native_value = "success"
        else:
            self._attr_native_value = "failed"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        summary = self.coordinator.data.optimizer_summary or {}
        d = self.coordinator.data
        from custom_components.localshift.forecast.analysis_resolver import (
            ConfidenceResolver,
        )

        resolver = ConfidenceResolver(
            getattr(d, "solcast_analysis_today", None),
            getattr(d, "solcast_analysis_tomorrow", None),
            absent_confidence=getattr(d, "solar_absent_confidence", 1.0),
        )
        now = dt_util.now()
        confidences = [
            resolver.get_confidence(now + timedelta(hours=i)) for i in range(24)
        ]
        avg_confidence = sum(confidences) / len(confidences) if confidences else 1.0

        dw_entry_actual_at = getattr(d, "dw_entry_actual_at", None)

        attributes = {
            "enabled": summary.get("enabled", False),
            "success": summary.get("success", False),
            "error_message": summary.get("error_message"),
            "computed_at": summary.get("cycle_timestamp_iso")
            or summary.get("computed_at"),
            "config_options": summary.get("config_options", {}),
            "parity_completeness_pct": summary.get("parity_completeness_pct"),
            "parity_defaulted_fields": summary.get("parity_defaulted_fields", {}),
            "alignment_valid": summary.get("alignment_valid"),
            "alignment_issues": summary.get("alignment_issues", []),
            "alignment_warnings": summary.get("alignment_warnings", []),
            "planner_version": summary.get("planner_version"),
            "cycle_id": summary.get("cycle_id"),
            "solve_time_seconds": summary.get("solve_time_seconds"),
            "projected_net_cost": summary.get("projected_net_cost"),
            "terminal_shortfall_pct": summary.get("terminal_shortfall_pct"),
            "initial_soc_pct": summary.get("initial_soc_pct"),
            "peak_soc_pct": summary.get("peak_soc_pct"),
            "dw_entry_soc_pct": summary.get("dw_entry_soc_pct"),
            # Issue #1273: the plan's dw_entry_soc_pct uses the raw solar forecast;
            # these are solar-only SOC entering the window, raw and discounted by
            # forecast accuracy (what the charge decisions plan on).
            "dw_entry_solar_only_soc_pct": summary.get("dw_entry_solar_only_soc_pct"),
            "dw_entry_solar_only_discounted_soc_pct": summary.get(
                "dw_entry_solar_only_discounted_soc_pct"
            ),
            # Next-window tail (issue #1033): where the plan switches to the
            # window after the horizon, and the SOC it holds for it there. The
            # status says why the three below are null when they are.
            "next_window_tail_status": summary.get("next_window_tail_status"),
            "next_window_gap_min": summary.get("next_window_gap_min"),
            "next_window_tail_start_idx": summary.get("next_window_tail_start_idx"),
            "next_window_required_soc_pct": summary.get("next_window_required_soc_pct"),
            "next_window_entry_soc_pct": summary.get("next_window_entry_soc_pct"),
            # Spike-event pre-charge. slot_count == 0 is the ordinary day (nothing
            # qualified); a non-zero count with accepted False is usually a benign
            # tie — the delta is what separates that from a real guard rejection.
            "spike_funding_slot_count": summary.get("spike_funding_slot_count"),
            "spike_funding_accepted": summary.get("spike_funding_accepted"),
            "spike_funding_net_cost_delta": summary.get("spike_funding_net_cost_delta"),
            # Negative-FIT avoidance materiality (Issue #1103): the window's
            # spill cost against the dollar threshold it has to reach.
            "negative_fit_spill_cost": summary.get("negative_fit_spill_cost"),
            "negative_fit_spill_exposure": summary.get("negative_fit_spill_exposure"),
            "negative_fit_spill_threshold": summary.get("negative_fit_spill_threshold"),
            "negative_fit_suppressed": summary.get("negative_fit_suppressed"),
            "negative_fit_window_open": summary.get("negative_fit_window_open"),
            "negative_fit_held_open": summary.get("negative_fit_held_open"),
            "negative_fit_recovery_solar_factor": summary.get(
                "negative_fit_recovery_solar_factor"
            ),
            "negative_fit_floor_now_pct": summary.get("negative_fit_floor_now_pct"),
            # Projected (above) and actual (below) sit together deliberately. These
            # five read from `d`, not `summary`: the summary is rebuilt every cycle
            # and is empty on a failed cycle — precisely when the real entry SOC
            # matters most — and its dw_entry_soc_pct rolls over to tomorrow's window
            # the instant today's DW starts, which erased the 2026-07-27 miss.
            "dw_entry_actual_soc_pct": getattr(d, "dw_entry_actual_soc_pct", None),
            "dw_entry_actual_at": (
                dw_entry_actual_at.isoformat()
                if dw_entry_actual_at is not None
                else None
            ),
            "dw_entry_actual_shortfall_pct": getattr(
                d, "dw_entry_actual_shortfall_pct", None
            ),
            "dw_entry_actual_target_pct": getattr(
                d, "dw_entry_actual_target_pct", None
            ),
            "precharge_backstop_active": getattr(
                d, "optimizer_precharge_backstop_active", False
            ),
            # Issue #1282: Tesla's midday hold, whether the committed boost is
            # solar-only, and how long a solar-only top-up can still wait.
            "tesla_hold_active": getattr(d, "tesla_hold_active", False),
            "tesla_hold_branch": getattr(d, "tesla_hold_branch", None),
            "tesla_hold_slack_min": getattr(d, "tesla_hold_slack_min", None),
            "boost_solar_only": getattr(d, "boost_solar_only", False),
            "solar_topup_slack_min": _resolve_optional(
                summary, d, "solar_topup_slack_min", None
            ),
            # Runway telemetry for the pre-charge backstop (2026-07-28). Both are
            # solver-derived OptimizerConfig fields, so the summary is their natural
            # home (same as terminal_shortfall_pct); the coordinator-data fallback
            # keeps them visible if the engine publishes them alongside
            # precharge_backstop_active instead, and both resolve to the dormant
            # default when neither carries them.
            "precharge_runway_slack_min": _resolve_optional(
                summary, d, "precharge_runway_slack_min", None
            ),
            "export_floor_pct": _resolve_optional(summary, d, "export_floor_pct", None),
            # Issue #1119: the price slot 0 was committed on, its source and
            # Amber's estimate flag, beside the live sensor readings.
            "slot0_price": summary.get("slot0_price") or {},
            # Issue #1120: whether slot 0 counted as a genuine price spike, the
            # rebuy price it was judged against and the sell price it needed.
            "spike_export": summary.get("spike_export") or {},
            "hard_floor_suppressed_by_solar": _resolve_optional(
                summary, d, "hard_floor_suppressed_by_solar", False
            ),
            "forecast_accuracy": summary.get("forecast_accuracy"),
            "accuracy_discount_factor": summary.get("accuracy_discount_factor"),
            "solar_confidence_avg": avg_confidence,
            "solar_confidence_regime": (
                "high"
                if avg_confidence >= 0.7
                else "medium"
                if avg_confidence >= 0.4
                else "low"
            ),
            "solar_blend_applied": avg_confidence < 1.0,
        }
        # #1277/#1418: ``success`` is about the solve. Present only while the
        # battery is not following what it produced.
        if d.battery_not_following_reason:
            attributes["battery_not_following"] = d.battery_not_following_reason
        return attributes

    @property
    def icon(self) -> str:
        status = self._attr_native_value
        if self.coordinator.data.battery_not_following_reason:
            return "mdi:alert-outline"
        if status == "success":
            return "mdi:check-circle-outline"
        elif status == "failed":
            return "mdi:alert-circle-outline"
        else:
            return "mdi:minus-circle-outline"


class SolarForecastAccuracySensor(LocalShiftSensorBase):
    _attr_unique_id = "localshift_solar_forecast_accuracy"
    _attr_name = "Solar Forecast Accuracy"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:solar-power-variant"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def _update_from_coordinator(self) -> None:
        # None until enough samples are collected (#881) — surfaces as
        # 'unknown'/'insufficient data' rather than a fabricated perfect 100%.
        self._attr_native_value = getattr(
            self.coordinator.data, "solar_forecast_accuracy", None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return getattr(self.coordinator.data, "solar_bias_metrics", {})
