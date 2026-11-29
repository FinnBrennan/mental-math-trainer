"""Tests for the Thompson Sampling drill selector."""
from __future__ import annotations

import numpy as np
import pandas as pd
import duckdb
import pytest

from mental_math.ingest.store import ensure_schema, write_problems, write_session
from mental_math.features import compute_latency_bands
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

    def test_known_weak_arm_dominates_with_high_alpha(self, duck):
        """An arm with very high alpha (many struggling observations) should
        almost always be selected when sampled with many trials."""
        ranked = _bands_with_two_add_bands(duck)
        # Give band [2,11]x[2,11] a very high alpha → consistently selected
        band2 = ranked[ranked["band_a_min"] == 2].iloc[0]
        duck.execute(
            """
            INSERT INTO ts_arms (user_id, op, band_a_min, band_b_min, alpha, beta, n_trials, updated_at)
            VALUES (?, ?, ?, ?, 100.0, 1.0, 100, now())
            """,
            [USER, band2["op"], int(band2["band_a_min"]), int(band2["band_b_min"])],
        )

        # With high alpha, this band should always win n=1 selection
        rng = np.random.default_rng(0)
        selected_band2 = 0
        for _ in range(20):
            r = select_drills(ranked, duck, USER, n=1, rng=rng)
            if r.iloc[0]["band_a_min"] == 2:
                selected_band2 += 1
        assert selected_band2 >= 15  # overwhelming majority


# ---------------------------------------------------------------------------
# update_arms — feedback loop
# ---------------------------------------------------------------------------

class TestUpdateArms:
    def _write_problems_and_bands(self, duck, latencies: list[int]):
        """Write problems and return band_avgs DataFrame."""
        problems = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=lat)
                    for i, lat in enumerate(latencies)]
        write_problems(duck, problems, 120)
        return compute_latency_bands(duck, USER)

    def test_new_arm_created_on_first_observation(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        update_arms(duck, USER, SID, band_avgs)
        count = duck.execute("SELECT count(*) FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
        assert count == 1

    def test_slow_problems_increment_alpha(self, duck):
        # avg ≈ 1100; all problems at 2000 (slow) → alpha should increase
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        # Clear and add slow problems in a second session
        duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
        slow_probs = [_problem(50 + i, i, latency_ms=2000) for i in range(3)]
        write_problems(duck, slow_probs, 120)

        update_arms(duck, USER, SID, band_avgs)
        row = duck.execute("SELECT alpha, beta FROM ts_arms WHERE user_id = ?", [USER]).fetchone()
        assert row[0] > 1.0  # alpha incremented
        assert row[1] == 1.0  # beta unchanged (prior only)

    def test_fast_problems_increment_beta(self, duck):
        # avg ≈ 3000; fast problems at 500 (< 3000 * 0.9) → beta should increase
        band_avgs = self._write_problems_and_bands(duck, [2800, 3000, 3200])
        duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
        fast_probs = [_problem(50 + i, i, latency_ms=500) for i in range(3)]
        write_problems(duck, fast_probs, 120)

        update_arms(duck, USER, SID, band_avgs)
        row = duck.execute("SELECT alpha, beta FROM ts_arms WHERE user_id = ?", [USER]).fetchone()
        assert row[1] > 1.0  # beta incremented
        assert row[0] == 1.0  # alpha unchanged

    def test_subsequent_observations_accumulate(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        # First session: slow
        update_arms(duck, USER, SID, band_avgs)
        alpha1 = duck.execute("SELECT alpha FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
        # Second call with same (slow) session adds more alpha
        update_arms(duck, USER, SID, band_avgs)
        alpha2 = duck.execute("SELECT alpha FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
        assert alpha2 > alpha1

    def test_no_update_on_empty_band_avgs(self, duck):
        self._write_problems_and_bands(duck, [1000, 1100, 1200])
        empty_bands = compute_latency_bands(duck, "other-user-no-data")
        update_arms(duck, USER, SID, empty_bands)
        count = duck.execute("SELECT count(*) FROM ts_arms").fetchone()[0]
        assert count == 0

    def test_no_update_on_session_with_no_solved(self, duck):
        band_avgs = self._write_problems_and_bands(duck, [1000, 1100, 1200])
        # Write a session with no solved problems
        duck.execute("UPDATE problems SET solved_ms = NULL, latency_ms = NULL WHERE session_id = ?", [SID])
        update_arms(duck, USER, SID, band_avgs)
        count = duck.execute("SELECT count(*) FROM ts_arms").fetchone()[0]
        assert count == 0
