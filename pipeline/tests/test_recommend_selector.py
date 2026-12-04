"""Tests for the Thompson Sampling drill selector."""
from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd
import pytest

from mental_math.features import compute_latency_bands
from mental_math.ingest.store import ensure_schema, write_problems, write_session
from mental_math.models import rank_weaknesses
from mental_math.recommend.selector import select_drills, update_arms

USER = "aaaaaaaa-1111-0000-0000-000000000001"
SID  = "bbbbbbbb-1111-0000-0000-000000000001"


def _session(sid=SID):
    return {
        "id": sid, "user_id": USER, "mode": "ranked", "ruleset": "default_v1",
        "score": 10, "duration_s": 120, "started_at": None,
        "seed": 1, "app_version": "0.1.0", "settings": {},
    }


def _problem(pid, seq, op="add", a=5, b=5, answer=10, latency_ms=1000, sid=SID):
    return {
        "id": pid, "session_id": sid, "user_id": USER, "seq": seq,
        "op": op, "a": a, "b": b, "answer": answer,
        "shown_ms": 1000,
        "solved_ms": 1000 + latency_ms,
        "latency_ms": latency_ms,
        "keystrokes": [],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, _session())
    return db


def _bands_with_two_add_bands(duck):
    """Write 3+3 add problems in two bands and return computed bands."""
    problems = []
    for i in range(3):
        problems.append(_problem(i,      i,      op="add", a=5,  b=5,  answer=10, latency_ms=1000))
        problems.append(_problem(10 + i, 10 + i, op="add", a=15, b=15, answer=30, latency_ms=2000))
    write_problems(duck, problems, 120)
    bands  = compute_latency_bands(duck, USER)
    return rank_weaknesses(bands)


# ---------------------------------------------------------------------------
# select_drills — basic behaviour
# ---------------------------------------------------------------------------

class TestSelectDrills:
    def test_returns_at_most_n_rows(self, duck):
        ranked = _bands_with_two_add_bands(duck)
        result = select_drills(ranked, duck, USER, n=1)
        assert len(result) == 1

    def test_returns_all_when_fewer_than_n(self, duck):
        ranked = _bands_with_two_add_bands(duck)
        result = select_drills(ranked, duck, USER, n=10)
        assert len(result) == 2

    def test_columns_preserved(self, duck):
        ranked = _bands_with_two_add_bands(duck)
        result = select_drills(ranked, duck, USER, n=4)
        for col in ("op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
                    "avg_latency_ms", "sample_count"):
            assert col in result.columns

    def test_no_internal_theta_column_in_output(self, duck):
        ranked = _bands_with_two_add_bands(duck)
        result = select_drills(ranked, duck, USER, n=4)
        assert "_theta" not in result.columns
        assert "alpha" not in result.columns
        assert "beta"  not in result.columns

    def test_empty_ranked_returns_empty(self, duck):
        empty = rank_weaknesses(compute_latency_bands(duck, USER))
        result = select_drills(empty, duck, USER, n=4)
        assert result.empty

    def test_deterministic_with_fixed_rng(self, duck):
        ranked = _bands_with_two_add_bands(duck)
        rng1 = np.random.default_rng(42)
        rng2 = np.random.default_rng(42)
        r1 = select_drills(ranked, duck, USER, n=4, rng=rng1)
        r2 = select_drills(ranked, duck, USER, n=4, rng=rng2)
        pd.testing.assert_frame_equal(r1, r2)

    def test_higher_points_lost_band_dominates(self, duck):
        """The band with much higher avg_latency_ms (more points_lost) should
        be selected far more often across many random samples."""
        ranked = _bands_with_two_add_bands(duck)
        # band_a_min=12 has avg=2000ms, band_a_min=2 has avg=1000ms
        # With equal sample counts and target_ms=500, band [12,21] has more excess

        rng = np.random.default_rng(0)
        selected_slow = 0
        for _ in range(50):
            r = select_drills(ranked, duck, USER, n=1, rng=rng)
            if r.iloc[0]["band_a_min"] == 12:
                selected_slow += 1
        # The slower band should win the majority due to higher points_lost
        assert selected_slow >= 30  # at least 60% of selections


# ---------------------------------------------------------------------------
# update_arms — feedback loop
# ---------------------------------------------------------------------------

class TestUpdateArms:
    """update_arms is a no-op in v0.2 (latency-posterior replaced Beta-Bernoulli).
    These tests verify backward-compatibility: callers can still invoke it without errors."""

    def _write_problems_and_bands(self, duck, latencies: list[int]):
        problems = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=lat)
                    for i, lat in enumerate(latencies)]
        write_problems(duck, problems, 120)
        return compute_latency_bands(duck, USER)

    def test_update_arms_is_noop_no_ts_arms_written(self, duck):
        """update_arms no longer writes to ts_arms in v0.2."""
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        update_arms(duck, USER, SID, band_avgs)
        count = duck.execute("SELECT count(*) FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
        assert count == 0

    def test_update_arms_does_not_raise_on_slow_problems(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
        slow_probs = [_problem(50 + i, i, latency_ms=2000) for i in range(3)]
        write_problems(duck, slow_probs, 120)
        update_arms(duck, USER, SID, band_avgs)  # must not raise

    def test_update_arms_does_not_raise_on_fast_problems(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [2800, 3000, 3200])
        duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
        fast_probs = [_problem(50 + i, i, latency_ms=500) for i in range(3)]
        write_problems(duck, fast_probs, 120)
        update_arms(duck, USER, SID, band_avgs)  # must not raise

    def test_update_arms_idempotent_multiple_calls(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        update_arms(duck, USER, SID, band_avgs)
        update_arms(duck, USER, SID, band_avgs)
        count = duck.execute("SELECT count(*) FROM ts_arms").fetchone()[0]
        assert count == 0

    def test_update_arms_accepts_empty_band_avgs(self, duck):
        self._write_problems_and_bands(duck, [1000, 1100, 1200])
        empty_bands = compute_latency_bands(duck, "other-user-no-data")
        update_arms(duck, USER, SID, empty_bands)  # must not raise

    def test_update_arms_accepts_null_solved(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        duck.execute("UPDATE problems SET solved_ms = NULL, latency_ms = NULL WHERE session_id = ?", [SID])
        update_arms(duck, USER, SID, band_avgs)  # must not raise
