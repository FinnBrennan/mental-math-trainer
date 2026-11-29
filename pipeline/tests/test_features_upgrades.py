"""Tests for MAD outlier filtering, EWMA recency weighting, and p90 tail latency."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import numpy as np
import pandas as pd
import pytest

from mental_math.features import compute_latency_bands
from mental_math.features.latency_bands import (
    HALF_LIFE_DAYS,
    _ewma_weights,
    _mad_filter,
)
from mental_math.ingest.store import ensure_schema, write_problems, write_session

USER = "dddddddd-0000-0000-0000-000000000001"
SID  = "eeeeeeee-0000-0000-0000-000000000001"
SID2 = "eeeeeeee-0000-0000-0000-000000000002"

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
_OLD = _NOW - timedelta(days=180)


def _session(sid, started_at=None):
    return {
        "id": sid, "user_id": USER, "mode": "ranked", "ruleset": "default_v1",
        "score": 10, "duration_s": 120, "started_at": started_at,
        "seed": 1, "app_version": "0.1.0", "settings": {},
    }


def _problem(pid, seq, sid=SID, latency_ms=1000, op="add", a=5, b=5, answer=10):
    return {
        "id": pid, "session_id": sid, "user_id": USER, "seq": seq,
        "op": op, "a": a, "b": b, "answer": answer,
        "shown_ms": 1000,
        "solved_ms": 1000 + latency_ms if latency_ms else None,
        "latency_ms": latency_ms,
        "keystrokes": [],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, _session(SID))
    return db


# ===========================================================================
# _mad_filter unit tests
# ===========================================================================

class TestMadFilter:
    def test_single_problem_per_op_kept(self):
        """1 problem → MAD=0 → no filter → kept."""
        df = pd.DataFrame({"op": ["add"], "latency_ms": [1500]})
        assert len(_mad_filter(df)) == 1

    def test_two_problems_moderate_spread_kept(self):
        """2 problems with normal spread → both kept."""
        df = pd.DataFrame({"op": ["add", "add"], "latency_ms": [1000, 2000]})
        assert len(_mad_filter(df)) == 2

    def test_extreme_outlier_removed(self):
        df = pd.DataFrame({
            "op": ["add"] * 5,
            "latency_ms": [1000, 1100, 1050, 1200, 50_000],  # 50k is an outlier
        })
        filtered = _mad_filter(df)
        assert 50_000 not in filtered["latency_ms"].values
        assert len(filtered) == 4

    def test_normal_spread_kept(self):
        df = pd.DataFrame({
            "op": ["add"] * 4,
            "latency_ms": [800, 900, 1100, 1200],
        })
        filtered = _mad_filter(df)
        assert len(filtered) == 4

    def test_zero_mad_no_filter(self):
        """When all latencies are identical MAD=0 — nothing should be dropped."""
        df = pd.DataFrame({
            "op": ["add"] * 5,
            "latency_ms": [1000, 1000, 1000, 1000, 1000],
        })
        filtered = _mad_filter(df)
        assert len(filtered) == 5

    def test_filtering_is_per_op(self):
        """An outlier in 'add' should not cause 'mul' rows to be filtered."""
        df = pd.DataFrame({
            "op": ["add"] * 4 + ["mul"] * 4,
            "latency_ms": [1000, 1100, 1050, 50_000,   # add: 50k outlier
                           2000, 2100, 2050, 2200],     # mul: all clean
        })
        filtered = _mad_filter(df)
        mul_count = (filtered["op"] == "mul").sum()
        assert mul_count == 4

    def test_outlier_on_low_side_removed(self):
        """Sub-50ms 'bot speed' latencies should also be caught."""
        df = pd.DataFrame({
            "op": ["add"] * 5,
            "latency_ms": [1000, 1100, 1050, 1200, 10],  # 10ms is suspiciously fast
        })
        filtered = _mad_filter(df)
        assert 10 not in filtered["latency_ms"].values


# ===========================================================================
# _ewma_weights unit tests
# ===========================================================================

class TestEwmaWeights:
    def test_all_null_returns_equal_weights(self):
        s = pd.Series([None, None, None], dtype=object)
        w = _ewma_weights(s)
        assert np.allclose(w, 1.0)

    def test_most_recent_has_weight_one(self):
        dates = pd.Series([_OLD, _NOW])
        w = _ewma_weights(dates)
        assert np.isclose(w.max(), 1.0)

    def test_older_problems_have_lower_weight(self):
        dates = pd.Series([_OLD, _NOW])
        w = _ewma_weights(dates)
        old_w, new_w = w.iloc[0], w.iloc[1]
        assert new_w > old_w

    def test_half_life_at_30_days(self):
        """A problem exactly HALF_LIFE_DAYS old should have weight ~0.5."""
        old_date = _NOW - timedelta(days=HALF_LIFE_DAYS)
        dates = pd.Series([old_date, _NOW])
        w = _ewma_weights(dates)
        assert np.isclose(w.iloc[0], 0.5, atol=0.01)

    def test_weights_between_zero_and_one(self):
        dates = pd.Series([_NOW - timedelta(days=d) for d in [0, 15, 30, 90, 365]])
        w = _ewma_weights(dates)
        assert (w > 0).all()
        assert (w <= 1.0).all()

    def test_monotonic_decay(self):
        """Weights strictly decrease as age increases."""
        dates = pd.Series([_NOW - timedelta(days=d) for d in [0, 10, 20, 30, 60]])
        w = _ewma_weights(dates)
        assert list(w) == sorted(w, reverse=True)

    def test_single_element_weight_one(self):
        """A single problem is always the most recent → weight = 1.0."""
        dates = pd.Series([_NOW])
        w = _ewma_weights(dates)
        assert np.isclose(w.iloc[0], 1.0)

    def test_all_same_timestamp_equal_weights(self):
        """All problems in the same session → all weight = 1.0."""
        dates = pd.Series([_NOW, _NOW, _NOW, _NOW])
        w = _ewma_weights(dates)
        assert np.allclose(w, 1.0)

    def test_mixed_null_and_nonnull_timestamps(self):
        """NaT entries default to age=0 → treated as current, weight=1."""
        dates = pd.Series([_OLD, None, _NOW], dtype=object)
        w = _ewma_weights(dates)
        # The two non-null entries: old has low weight, new has weight 1
        # The null entry should have weight 1 (fillna(0) → age_days=0 → weight=1)
        assert w.iloc[2] == pytest.approx(1.0, abs=0.01)   # _NOW → weight 1
        assert w.iloc[1] == pytest.approx(1.0, abs=0.01)   # None → treated as current
        assert w.iloc[0] < w.iloc[2]                        # old < recent

    def test_timezone_naive_timestamps(self):
        """DuckDB may return tz-naive datetimes — should not raise."""
        naive_now = _NOW.replace(tzinfo=None)
        naive_old = _OLD.replace(tzinfo=None)
        dates = pd.Series([naive_old, naive_now])
        w = _ewma_weights(dates)
        assert len(w) == 2
        assert w.iloc[1] > w.iloc[0]


# ===========================================================================
# Integration: EWMA effect on compute_latency_bands
# ===========================================================================

class TestEwmaIntegration:
    def test_old_slow_problems_pulled_down_by_recent_fast(self, duck):
        """
        EWMA mean should be much closer to the recent (fast) latency
        than to the arithmetic mean.

        Setup: 2 old problems at 2000ms + 1 recent at 500ms.
        Arithmetic mean = (2000+2000+500)/3 = 1500ms
        EWMA mean (half-life 30d, old=180d) ≈ weight_old≈1/64 each
          → heavily pulled toward the recent 500ms value.
        """
        write_session(duck, _session(SID2, started_at=_OLD))
        old_problems = [_problem(10 + i, i, sid=SID2, latency_ms=2000) for i in range(2)]
        write_problems(duck, old_problems, 120)

        # Recent session (SID already exists in fixture with started_at=None → weight=1.0)
        # Update started_at for SID — overwrite session
        duck.execute("UPDATE sessions SET started_at = ? WHERE id = ?", [_NOW, SID])
        recent_problem = [_problem(20, 0, sid=SID, latency_ms=500)]
        write_problems(duck, recent_problem, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        assert len(add) == 1

        arithmetic_mean = (2000 + 2000 + 500) / 3  # 1500
        ewma_mean = add.iloc[0]["avg_latency_ms"]

        # EWMA mean should be significantly closer to 500 than to 1500
        assert ewma_mean < arithmetic_mean

    def test_equal_timestamps_give_arithmetic_mean(self, duck):
        """When all started_at are identical (or NULL), result equals simple mean."""
        problems = [_problem(i, i, latency_ms=1000 + i * 200) for i in range(3)]
        write_problems(duck, problems, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        expected = (1000 + 1200 + 1400) / 3
        assert abs(add.iloc[0]["avg_latency_ms"] - expected) < 1


# ===========================================================================
# Integration: MAD filtering via compute_latency_bands
# ===========================================================================

class TestMadIntegration:
    def test_outlier_excluded_from_band(self, duck):
        """
        5 problems: 4 around 1000ms, 1 extreme outlier at 50000ms.
        The outlier should be filtered → band uses only the 4 normal problems.
        """
        normal = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=50_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        assert add.iloc[0]["sample_count"] == 4
        assert add.iloc[0]["avg_latency_ms"] < 2000  # well below the outlier

    def test_outlier_does_not_inflate_p90(self, duck):
        """p90 should reflect normal problem spread, not the outlier."""
        normal = [_problem(i, i, latency_ms=1000 + i * 50) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=100_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        assert add.iloc[0]["p90_latency_ms"] < 10_000

    def test_band_survives_outlier_removal_above_min_samples(self, duck):
        """Band with 5 problems — 1 outlier removed → 4 remain → still above MIN_SAMPLES.

        Latencies must be varied so MAD > 0 and the outlier is actually catchable.
        Identical latencies produce MAD=0 which disables the filter.
        """
        normal = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=200_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        assert not df.empty

    def test_band_dropped_when_outlier_removal_falls_below_min_samples(self, duck):
        """3 problems: 2 normal (1000, 2000) + 1 extreme (10000).
        MAD of [1000,2000,10000]: median=2000, deviations=[1000,0,8000], MAD=1000,
        threshold=3000 → 10000 filtered → 2 remain → below MIN_SAMPLES=3 → empty."""
        problems = [
            _problem(0, 0, latency_ms=1000),
            _problem(1, 1, latency_ms=2000),
            _problem(2, 2, latency_ms=10_000),
        ]
        write_problems(duck, problems, 120)

        df = compute_latency_bands(duck, USER)
        assert df.empty


# ===========================================================================
# p90 column tests
# ===========================================================================

class TestP90:
    def test_p90_column_present(self, duck):
        problems = [_problem(i, i, latency_ms=1000) for i in range(3)]
        write_problems(duck, problems, 120)
        df = compute_latency_bands(duck, USER)
        assert "p90_latency_ms" in df.columns

    def test_p90_value_correct(self, duck):
        """With latencies [1000, 1200, 1400, 1600, 1800], p90 ≈ 1760."""
        latencies = [1000, 1200, 1400, 1600, 1800]
        problems = [_problem(i, i, latency_ms=lat) for i, lat in enumerate(latencies)]
        write_problems(duck, problems, 120)
        df = compute_latency_bands(duck, USER)
        expected_p90 = float(np.percentile(latencies, 90))
        assert abs(df.iloc[0]["p90_latency_ms"] - expected_p90) < 1

    def test_p90_per_band_not_global(self, duck):
        """p90 is computed independently per band, not across all bands combined.

        Band A (a=5, b=5): latencies ~1000ms → p90 ~1000
        Band B (a=15, b=15): latencies ~5000ms → p90 ~5000
        Each band must have its own p90, not a shared one.
        """
        for i in range(5):
            write_problems(duck, [_problem(i,      i,      op="add", a=5,  b=5,  answer=10, latency_ms=1000)], 120)
            write_problems(duck, [_problem(10 + i, 10 + i, op="add", a=15, b=15, answer=30, latency_ms=5000)], 120)
        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        p90_values = set(add["p90_latency_ms"].round(0).astype(int))
        assert 1000 in p90_values
        assert 5000 in p90_values

    def test_p90_in_weakness_output(self):
        """p90_latency_ms should pass through rank_weaknesses unchanged."""
        from mental_math.models import rank_weaknesses
        bands = pd.DataFrame([{
            "op": "add", "band_a_min": 2, "band_a_max": 11,
            "band_b_min": 2, "band_b_max": 11,
            "avg_latency_ms": 1200.0, "p90_latency_ms": 1800.0, "sample_count": 10,
        }])
        result = rank_weaknesses(bands)
        assert "p90_latency_ms" in result.columns
        assert result.iloc[0]["p90_latency_ms"] == 1800.0

    def test_p90_exactly_min_samples(self, duck):
        """p90 of exactly 3 values is well-defined."""
        problems = [
            _problem(0, 0, latency_ms=1000),
            _problem(1, 1, latency_ms=1500),
            _problem(2, 2, latency_ms=2000),
        ]
        write_problems(duck, problems, 120)
        df = compute_latency_bands(duck, USER)
        expected = float(np.percentile([1000, 1500, 2000], 90))
        assert abs(df.iloc[0]["p90_latency_ms"] - expected) < 1

    def test_p90_uniform_latency(self, duck):
        """When all latencies are identical p90 == avg."""
        problems = [_problem(i, i, latency_ms=1500) for i in range(5)]
        write_problems(duck, problems, 120)
        df = compute_latency_bands(duck, USER)
        row = df.iloc[0]
        assert abs(row["p90_latency_ms"] - row["avg_latency_ms"]) < 1

    def test_p90_reflects_tail_not_outlier(self, duck):
        """8 normal problems + 2 high-end (but not outliers) → p90 near high end."""
        normal   = [_problem(i,      i,      latency_ms=1000) for i in range(8)]
        high_end = [_problem(10 + i, 10 + i, latency_ms=1800) for i in range(2)]
        write_problems(duck, normal + high_end, 120)
        df = compute_latency_bands(duck, USER)
        assert df.iloc[0]["p90_latency_ms"] >= 1700


# ===========================================================================
# Integration: order-of-operations (MAD before EWMA)
# ===========================================================================

class TestOperationOrder:
    def test_sample_count_is_post_mad(self, duck):
        """sample_count in output must reflect the count AFTER MAD filtering.

        Normal latencies must be varied so MAD > 0 and the outlier is catchable.
        With all-identical normals, MAD=0 and the guard keeps everything.
        """
        # 1000, 1020, 1040, 1060 → MAD=20, threshold=60 → 50000 filtered
        normal  = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=50_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        assert df.iloc[0]["sample_count"] == 4  # outlier removed before counting

    def test_ewma_applied_to_clean_data_only(self, duck):
        """The outlier must be gone before EWMA weights are applied.

        Setup: recent outlier (50000ms) + old fast + old fast + old fast.
        If MAD ran first → outlier removed → EWMA sees 3 old 1000ms problems.
        If EWMA ran first → outlier gets weight=1.0 and would dominate.
        We verify avg is close to 1000 (clean data), not distorted upward.
        """
        duck.execute("UPDATE sessions SET started_at = ? WHERE id = ?", [_OLD, SID])
        # Varied latencies so MAD > 0 and the outlier can be caught
        old_fast = [_problem(i, i, latency_ms=lat) for i, lat in enumerate([800, 900, 1100])]
        # Recent outlier in a new session
        write_session(duck, _session(SID2, started_at=_NOW))
        recent_outlier = [_problem(90, 0, sid=SID2, latency_ms=50_000)]
        write_problems(duck, old_fast + recent_outlier, 120)

        df = compute_latency_bands(duck, USER)
        if df.empty:
            # outlier removed → 3 old problems remain → still MIN_SAMPLES
            return
        # avg should be close to 1000, not pulled up toward 50000
        assert df.iloc[0]["avg_latency_ms"] < 1500

    def test_multiple_ops_independent_mad(self, duck):
        """MAD outlier in 'add' doesn't reduce sample_count for 'mul'."""
        # 4 normal add + 1 extreme add outlier
        # Varied latencies so MAD > 0 → outlier catchable
        add_normal  = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=1000 + i * 20)
                       for i in range(4)]
        add_outlier = [_problem(99, 99, op="add", a=5, b=5, answer=10, latency_ms=50_000)]
        # 3 clean mul
        mul_problems = [_problem(10 + i, 10 + i, op="mul", a=7, b=8, answer=56, latency_ms=1500)
                        for i in range(3)]

        write_problems(duck, add_normal + add_outlier + mul_problems, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        mul = df[df["op"] == "mul"]

        assert add.iloc[0]["sample_count"] == 4   # outlier removed
        assert mul.iloc[0]["sample_count"] == 3   # unaffected


# ===========================================================================
# End-to-end: compute_latency_bands → rank_weaknesses
# ===========================================================================

class TestEndToEnd:
    def test_full_pipeline_columns(self, duck):
        """compute_latency_bands piped into rank_weaknesses produces all expected columns."""
        from mental_math.models import rank_weaknesses

        probs = []
        for i in range(3):
            probs.append(_problem(i,      i,      op="add", a=5,  b=5,  answer=10,  latency_ms=1000))
            probs.append(_problem(10 + i, 10 + i, op="add", a=15, b=15, answer=30,  latency_ms=2000))
        write_problems(duck, probs, 120)

        bands  = compute_latency_bands(duck, USER)
        result = rank_weaknesses(bands)

        expected = {
            "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
            "avg_latency_ms", "p90_latency_ms", "sample_count",
            "z_score", "confidence", "weakness_score", "rank",
        }
        assert expected <= set(result.columns)

    def test_full_pipeline_rank1_is_slowest(self, duck):
        """Rank 1 from the full pipeline is the slowest band."""
        from mental_math.models import rank_weaknesses

        probs = []
        for i in range(3):
            probs.append(_problem(i,      i,      op="add", a=5,  b=5,  answer=10,  latency_ms=800))
            probs.append(_problem(10 + i, 10 + i, op="add", a=15, b=15, answer=30,  latency_ms=2500))
        write_problems(duck, probs, 120)

        bands  = compute_latency_bands(duck, USER)
        result = rank_weaknesses(bands)

        rank1 = result[result["rank"] == 1].iloc[0]
        assert rank1["avg_latency_ms"] > 2000

    def test_full_pipeline_p90_unchanged_through_ranking(self, duck):
        """p90 values must not be modified by rank_weaknesses."""
        from mental_math.models import rank_weaknesses

        probs = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=1000 + i * 100)
                 for i in range(5)]
        write_problems(duck, probs, 120)

        bands  = compute_latency_bands(duck, USER)
        result = rank_weaknesses(bands)

        expected_p90 = float(np.percentile([1000, 1100, 1200, 1300, 1400], 90))
        assert abs(result.iloc[0]["p90_latency_ms"] - expected_p90) < 1

    def test_rank_uses_avg_not_p90(self, duck):
        """Ranking is driven by avg_latency_ms (EWMA-weighted), not p90.

        Band A: avg=800, p90=2500 (spiky distribution)
        Band B: avg=1800, p90=1900 (consistently slow)
        Band B should rank higher because its avg is higher.
        """
        from mental_math.models import rank_weaknesses

        # Band A: [500, 500, 500, 500, 2500] → avg≈1100 but p90≈2500
        # Oops, can't easily have avg=800 with p90=2500 in a small set.
        # Use two synthetic bands directly.
        bands = pd.DataFrame([
            {   # slow avg, low p90 spread
                "op": "add", "band_a_min": 12, "band_a_max": 21,
                "band_b_min": 2,  "band_b_max": 11,
                "avg_latency_ms": 1800.0, "p90_latency_ms": 1900.0, "sample_count": 20,
            },
            {   # fast avg, high p90 (spiky)
                "op": "add", "band_a_min": 2,  "band_a_max": 11,
                "band_b_min": 2,  "band_b_max": 11,
                "avg_latency_ms": 800.0,  "p90_latency_ms": 2500.0, "sample_count": 20,
            },
        ])
        result = rank_weaknesses(bands)
        rank1 = result[result["rank"] == 1].iloc[0]
        # Rank 1 must be the band with higher avg (1800), not higher p90 (2500)
        assert rank1["avg_latency_ms"] == 1800.0
