"""Issue #1282: recognising Tesla's midday charge hold."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.localshift.engine.tesla_hold import TeslaHoldDetector

T0 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)


class TestTeslaHoldDetector:
    def _feed(self, det, minute, soc=78.0, batt=0.0, grid=-4.5, target=100.0):
        return det.update(T0 + timedelta(minutes=minute), soc, target, batt, grid)

    def test_recognised_only_after_fifteen_minutes(self):
        det = TeslaHoldDetector()
        assert [self._feed(det, m) for m in (0, 5, 10)] == [False, False, False]
        assert self._feed(det, 15) is True
        assert det.plateau_soc == 78.0

    def test_export_under_one_kw_is_not_a_hold(self):
        det = TeslaHoldDetector()
        assert not any(self._feed(det, m, grid=-0.8) for m in range(0, 31, 5))

    def test_charging_battery_is_not_a_hold(self):
        det = TeslaHoldDetector()
        assert not any(self._feed(det, m, batt=-3.0) for m in range(0, 31, 5))

    def test_broken_signature_restarts_the_clock(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10):
            self._feed(det, m)
        self._feed(det, 12, grid=0.5)  # importing: the candidate resets
        assert [self._feed(det, m) for m in (15, 20, 25)] == [False, False, False]
        assert self._feed(det, 30) is True

    def test_a_short_small_charge_burst_keeps_the_clock(self):
        """Under 1 kW for under 2 minutes, still exporting: still a candidate."""
        det = TeslaHoldDetector()
        for m in (0, 5, 10):
            self._feed(det, m)
        self._feed(det, 11, batt=-0.8, grid=-3.7)
        self._feed(det, 12, batt=-0.8, grid=-3.7)
        assert self._feed(det, 15) is True

    def test_a_burst_of_one_kw_or_more_restarts_the_clock(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10):
            self._feed(det, m)
        self._feed(det, 11, batt=-1.2, grid=-3.3)
        assert [self._feed(det, m) for m in (12, 15, 20, 25)] == [False] * 4
        assert self._feed(det, 27) is True

    def test_a_burst_of_two_minutes_or_more_restarts_the_clock(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10):
            self._feed(det, m)
        for m in (11, 12, 13):
            self._feed(det, m, batt=-0.8, grid=-3.7)
        assert [self._feed(det, m) for m in (14, 15, 20, 25)] == [False] * 4
        assert self._feed(det, 29) is True

    def test_a_gap_in_observations_restarts_the_clock(self):
        """A candidate seen 20 minutes ago (the in-lock path skipped since) must
        not latch on the next observation."""
        det = TeslaHoldDetector()
        self._feed(det, 0)
        assert self._feed(det, 20) is False
        assert det.candidate_since == T0 + timedelta(minutes=20)
        assert [self._feed(det, m) for m in (25, 30)] == [False, False]
        assert self._feed(det, 35) is True

    def test_survives_teslas_brief_charge_bursts(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert self._feed(det, 20, soc=79.5, batt=-3.9, grid=0.0) is True
        assert self._feed(det, 25, soc=79.5) is True

    def test_a_real_resume_ends_it(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert self._feed(det, 30, soc=82.0, batt=-4.0, grid=0.0) is False
        assert det.held is False

    def test_reaching_target_ends_it(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert self._feed(det, 20, soc=100.0) is False

    def test_missing_readings_change_nothing(self):
        det = TeslaHoldDetector()
        assert det.update(T0, None, 100.0, 0.0, -4.5) is False
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert det.update(T0, 78.0, 100.0, None, -4.5) is True

    def test_signature_gone_for_a_while_clears_it(self):
        """Review nit: with SOC still on the plateau but no idle-while-exporting
        signature (the export stopped), the hold ends after a bounded time."""
        det = TeslaHoldDetector()
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert self._feed(det, 20, batt=0.0, grid=0.0) is True  # lost, not yet 10 min
        assert self._feed(det, 25, batt=0.0, grid=0.0) is True
        assert self._feed(det, 30, batt=0.0, grid=0.0) is False
        assert det.held is False

    def test_signature_returning_restarts_the_lost_clock(self):
        det = TeslaHoldDetector()
        for m in (0, 5, 10, 15):
            self._feed(det, m)
        assert self._feed(det, 20, batt=0.0, grid=0.0) is True
        assert self._feed(det, 25) is True  # signature back
        assert self._feed(det, 30, batt=0.0, grid=0.0) is True
        assert self._feed(det, 35, batt=0.0, grid=0.0) is True
