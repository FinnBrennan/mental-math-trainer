"""Tests for MAD outlier filtering, EWMA recency weighting, and p90 tail latency."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import numpy as np
import pandas as pd
import pytest

import numpy as np

from mental_math.features import compute_latency_bands
from mental_math.features.latency_bands import (
    HALF_LIFE_DAYS,
    LATENCY_CAP_MS,
    _clean_latencies,
    _ewma_weights,
    _mad_filter,  # backward-compat alias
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
# _clean_latencies unit tests  (replaces _mad_filter tests)
# ===========================================================================

class TestCleanLatencies:
    def test_normal_problems_kept(self):
        """Problems in normal range pass through unchanged."""
        df = pd.DataFrame({"op": ["add"] * 4, "latency_ms": [800, 900, 1100, 1200]})
        result = _clean_latencies(df)
        assert len(result) == 4

    def test_extreme_outlier_capped_not_removed(self):
        """50,000ms stall is capped to LATENCY_CAP_MS, not dropped."""
        df = pd.DataFrame({"op": ["add"] * 5, "latency_ms": [1000, 1100, 1050, 1200, 50_000]})
        result = _clean_latencies(df)
        assert len(result) == 5
        assert LATENCY_CAP_MS in result["latency_ms"].values
        assert 50_000 not in result["latency_ms"].values

    def test_sub_300ms_dropped(self):
        """Latency < 300ms (bot-speed) is dropped."""
        df = pd.DataFrame({"op": ["add"] * 5, "latency_ms": [1000, 1100, 1050, 1200, 10]})
        result = _clean_latencies(df)
        assert 10 not in result["latency_ms"].values
        assert len(result) == 4

    def test_blur_flagged_dropped(self):
        """Problems with n_blur > 0 are dropped."""
        df = pd.DataFrame({
            "op": ["add", "add", "add"],
            "latency_ms": [1000, 1200, 1500],
            "n_blur": [0, 1, 0],
        })
        result = _clean_latencies(df)
        assert len(result) == 2
        assert 1200 not in result["latency_ms"].values

    def test_cap_is_latency_cap_ms(self):
        """Cap is exactly LATENCY_CAP_MS."""
        df = pd.DataFrame({"op": ["add"], "latency_ms": [LATENCY_CAP_MS + 5000]})
        result = _clean_latencies(df)
        assert result.iloc[0]["latency_ms"] == LATENCY_CAP_MS

    def test_regression_div12_survives(self):
        """÷12 problems around 12,000ms must all survive and be capped, not removed."""
        # Simulate ÷12 (slow ~12s) alongside fast ÷2 (~1500ms)
        slow = pd.DataFrame({"op": ["div"] * 10, "latency_ms": [11000, 12000, 13000, 12500, 11500,
                                                                   10800, 12200, 13500, 11800, 12800]})
        fast = pd.DataFrame({"op": ["div"] * 5, "latency_ms": [1400, 1500, 1600, 1550, 1450]})
        df = pd.concat([slow, fast], ignore_index=True)
        result = _clean_latencies(df)
        # All 15 should survive (slow ones capped, fast ones kept)
        assert len(result) == 15


# Backward-compat shim — _mad_filter is now an alias; keep these smoke tests
class TestMadFilter:
    def test_single_problem_per_op_kept(self):
        df = pd.DataFrame({"op": ["add"], "latency_ms": [1500]})
        assert len(_mad_filter(df)) == 1

    def test_outlier_on_low_side_removed(self):
        df = pd.DataFrame({"op": ["add"] * 5, "latency_ms": [1000, 1100, 1050, 1200, 10]})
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
        EWMA geometric mean pulls heavily toward recent problems.

        Setup: 2 old problems at 2000ms + 1 recent at 500ms.
        Arithmetic mean = (2000+2000+500)/3 = 1500ms
        EWMA geo-mean (half-life 30d, old=180d, weight_old≈1/64 each)
          → heavily pulled toward the recent 500ms value.
        """
        write_session(duck, _session(SID2, started_at=_OLD))
        old_problems = [_problem(10 + i, i, sid=SID2, latency_ms=2000) for i in range(2)]
        write_problems(duck, old_problems, 120)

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

    def test_equal_timestamps_give_geometric_mean(self, duck):
        """When all started_at are identical (or NULL), result equals geometric mean."""
        problems = [_problem(i, i, latency_ms=1000 + i * 200) for i in range(3)]
        write_problems(duck, problems, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        expected_geo = np.exp(np.mean(np.log([1000, 1200, 1400])))
        assert abs(add.iloc[0]["avg_latency_ms"] - expected_geo) < 1


# ===========================================================================
# Integration: MAD filtering via compute_latency_bands
# ===========================================================================

class TestMadIntegration:
    def test_stall_capped_not_removed(self, duck):
        """50,000ms stall is capped to LATENCY_CAP_MS — sample_count stays 5."""
        normal = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=50_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        assert add.iloc[0]["sample_count"] == 5
        assert add.iloc[0]["avg_latency_ms"] > 1000   # stall pushed avg up (capped at 15s)
        assert add.iloc[0]["avg_latency_ms"] < 50_000  # but not 50s

    def test_capped_stall_does_not_inflate_p90_to_original(self, duck):
        """p90 is based on capped latencies, not raw 100,000ms."""
        normal = [_problem(i, i, latency_ms=1000 + i * 50) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=100_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        assert add.iloc[0]["p90_latency_ms"] <= LATENCY_CAP_MS

    def test_band_survives_with_capped_stall(self, duck):
        """5 problems including a stall → all 5 kept (stall capped) → band present."""
        normal = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=200_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        assert not df.empty

    def test_band_survives_regardless_of_slow_latency(self, duck):
        """3 problems with one slow (10s) → all 3 survive (slow is kept, capped if needed)."""
        problems = [
            _problem(0, 0, latency_ms=1000),
            _problem(1, 1, latency_ms=2000),
            _problem(2, 2, latency_ms=10_000),
        ]
        write_problems(duck, problems, 120)

        df = compute_latency_bands(duck, USER)
        assert not df.empty  # all 3 kept → above MIN_SAMPLES

    def test_band_dropped_only_when_low_speed_problems_cut_to_below_min_samples(self, duck):
        """If sub-300ms problems are removed and that leaves < MIN_SAMPLES, band is dropped."""
        problems = [
            _problem(0, 0, latency_ms=100),  # < 300ms → dropped
            _problem(1, 1, latency_ms=150),  # < 300ms → dropped
            _problem(2, 2, latency_ms=1000),  # kept
            _problem(3, 3, latency_ms=1200),  # kept
        ]
        # Only 2 kept → below MIN_SAMPLES=3 → empty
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
    def test_sample_count_includes_capped_stalls(self, duck):
        """sample_count counts capped problems — stalls are kept, not removed."""
        normal  = [_problem(i, i, latency_ms=1000 + i * 20) for i in range(4)]
        outlier = [_problem(99, 99, latency_ms=50_000)]
        write_problems(duck, normal + outlier, 120)

        df = compute_latency_bands(duck, USER)
        assert df.iloc[0]["sample_count"] == 5  # outlier capped, not removed

    def test_capped_stall_raises_avg_above_normal(self, duck):
        """A capped stall (15s) pulls geometric mean up above the normal cluster."""
        duck.execute("UPDATE sessions SET started_at = ? WHERE id = ?", [_OLD, SID])
        old_fast = [_problem(i, i, latency_ms=lat) for i, lat in enumerate([800, 900, 1100])]
        write_session(duck, _session(SID2, started_at=_NOW))
        recent_stall = [_problem(90, 0, sid=SID2, latency_ms=50_000)]
        write_problems(duck, old_fast + recent_stall, 120)

        df = compute_latency_bands(duck, USER)
        # Stall capped at 15000ms with high EWMA weight → avg > normal cluster
        assert not df.empty
        assert df.iloc[0]["avg_latency_ms"] > 1200   # pulled up by capped stall

    def test_multiple_ops_independent_cleaning(self, duck):
        """Sub-300ms drop in 'add' doesn't reduce sample_count for 'mul'."""
        add_normal  = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=1000 + i * 20)
                       for i in range(4)]
        add_fast    = [_problem(99, 99, op="add", a=5, b=5, answer=10, latency_ms=50)]  # dropped
        mul_problems = [_problem(10 + i, 10 + i, op="mul", a=7, b=8, answer=56, latency_ms=1500)
                        for i in range(3)]

        write_problems(duck, add_normal + add_fast + mul_problems, 120)

        df = compute_latency_bands(duck, USER)
        add = df[df["op"] == "add"]
        mul = df[df["op"] == "mul"]

        assert add.iloc[0]["sample_count"] == 4   # 50ms dropped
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
        assert abs(result.iloc[0]["p90_latency_ms"] - expected_p90) < 2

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
