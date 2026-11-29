"""Tests for the weakness ranking model."""
from __future__ import annotations

import pandas as pd
import numpy as np
import pytest

from mental_math.models import rank_weaknesses

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _band(op, a_min, a_max, b_min, b_max, avg_latency_ms, sample_count, p90=None):
    return {
        "op": op,
        "band_a_min": a_min, "band_a_max": a_max,
        "band_b_min": b_min, "band_b_max": b_max,
        "avg_latency_ms": avg_latency_ms,
        "p90_latency_ms": p90 if p90 is not None else avg_latency_ms * 1.3,
        "sample_count": sample_count,
    }


def _df(*rows):
    return pd.DataFrame(list(rows))


# ---------------------------------------------------------------------------
# Empty input
# ---------------------------------------------------------------------------

def test_empty_input_returns_empty():
    empty = pd.DataFrame(columns=[
        "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
        "avg_latency_ms", "p90_latency_ms", "sample_count",
    ])
    result = rank_weaknesses(empty)
    assert result.empty
    for col in ("z_score", "confidence", "weakness_score", "rank"):
        assert col in result.columns


# ---------------------------------------------------------------------------
# Output schema
# ---------------------------------------------------------------------------

def test_output_has_required_columns():
    df = _df(_band("add", 2, 11, 2, 11, 1000, 10))
    result = rank_weaknesses(df)
    for col in ("op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
                "avg_latency_ms", "p90_latency_ms", "sample_count", "z_score", "confidence",
                "weakness_score", "rank"):
        assert col in result.columns


def test_row_count_preserved():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 1500, 10),
        _band("add", 22, 31, 2, 11, 2000, 10),
    )
    result = rank_weaknesses(df)
    assert len(result) == 3


# ---------------------------------------------------------------------------
# Ranking correctness
# ---------------------------------------------------------------------------

def test_slowest_band_gets_rank_1():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 2000, 10),  # slowest
        _band("add", 22, 31, 2, 11, 1500, 10),
    )
    result = rank_weaknesses(df)
    top = result[result["rank"] == 1].iloc[0]
    assert top["band_a_min"] == 12
    assert top["avg_latency_ms"] == 2000


def test_rank_sorted_ascending():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 2000, 10),
        _band("add", 22, 31, 2, 11, 1500, 10),
    )
    result = rank_weaknesses(df)
    ranks = result["rank"].tolist()
    assert ranks == sorted(ranks)


def test_ranks_are_unique_when_scores_differ():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 1500, 10),
        _band("add", 22, 31, 2, 11, 2000, 10),
    )
    result = rank_weaknesses(df)
    assert result["rank"].nunique() == 3


# ---------------------------------------------------------------------------
# Z-score is per-op (not global)
# ---------------------------------------------------------------------------

def test_z_score_computed_per_op():
    """A band with the same absolute latency should get the same z_score
    regardless of what latencies look like in other ops."""
    # add: uniform latencies → all z_scores == 0
    # mul: one slow outlier
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 1000, 10),
        _band("mul", 2,  3,  2, 11, 1000, 10),
        _band("mul", 4,  5,  2, 11, 5000, 10),  # slow mul band
    )
    result = rank_weaknesses(df)
    add_rows = result[result["op"] == "add"]
    assert all(abs(z) < 1e-9 for z in add_rows["z_score"])

    mul_slow = result[(result["op"] == "mul") & (result["avg_latency_ms"] == 5000)].iloc[0]
    assert mul_slow["z_score"] > 0


def test_rank_1_comes_from_per_op_outlier():
    """The slowest band within its op gets rank 1 even if its absolute
    latency is lower than a fast band in another op."""
    df = _df(
        # add: 1000 vs 3000 — the 3000 is a big add outlier
        _band("add", 2,  11, 2, 11, 1000, 20),
        _band("add", 12, 21, 2, 11, 3000, 20),
        # mul: uniform at 5000 absolute but no within-op spread
        _band("mul", 2, 3, 2, 11, 5000, 20),
        _band("mul", 4, 5, 2, 11, 5000, 20),
    )
    result = rank_weaknesses(df)
    rank1 = result[result["rank"] == 1].iloc[0]
    assert rank1["op"] == "add"
    assert rank1["avg_latency_ms"] == 3000


# ---------------------------------------------------------------------------
# Confidence / Bayesian shrinkage
# ---------------------------------------------------------------------------

def test_confidence_increases_with_sample_count():
    df = _df(
        _band("add", 2,  11, 2, 11, 2000, 3),   # low samples
        _band("add", 12, 21, 2, 11, 2000, 50),  # high samples (same latency)
    )
    result = rank_weaknesses(df)
    low  = result[result["sample_count"] == 3].iloc[0]
    high = result[result["sample_count"] == 50].iloc[0]
    assert high["confidence"] > low["confidence"]


def test_confidence_bounded_zero_to_one():
    df = _df(
        _band("add", 2, 11, 2, 11, 1500, 1),
        _band("add", 12, 21, 2, 11, 1500, 1000),
    )
    result = rank_weaknesses(df)
    assert (result["confidence"] >= 0).all()
    assert (result["confidence"] < 1).all()


def test_low_sample_band_does_not_outrank_confident_band():
    """A somewhat-slow band with 1 sample should not beat a band with the
    same z-score but many samples, because confidence shrinks the 1-sample score."""
    # latencies 1000 / 1800 / 2000, samples 20 / 1 / 20
    # z-scores (ddof=0): mu=1600, sigma≈432
    #   band_a: z≈-1.39  → score=-1.39*0.8  = -1.11
    #   band_b: z≈ 0.46  → score= 0.46*0.17 =  0.078   (1 sample)
    #   band_c: z≈ 0.93  → score= 0.93*0.8  =  0.74    (confident) ← rank 1
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 20),
        _band("add", 12, 21, 2, 11, 1800,  1),  # slightly slow, 1 sample
        _band("add", 22, 31, 2, 11, 2000, 20),  # moderately slow, confident
    )
    result = rank_weaknesses(df)
    rank1 = result[result["rank"] == 1].iloc[0]
    assert rank1["band_a_min"] == 22


# ---------------------------------------------------------------------------
# Uniform latency within op
# ---------------------------------------------------------------------------

def test_uniform_latency_all_z_zero():
    df = _df(
        _band("add", 2,  11, 2, 11, 1500, 10),
        _band("add", 12, 21, 2, 11, 1500, 10),
        _band("add", 22, 31, 2, 11, 1500, 10),
    )
    result = rank_weaknesses(df)
    assert all(abs(z) < 1e-9 for z in result["z_score"])
    assert all(abs(ws) < 1e-9 for ws in result["weakness_score"])


# ---------------------------------------------------------------------------
# Single band
# ---------------------------------------------------------------------------

def test_single_band_z_zero_rank_one():
    df = _df(_band("mul", 2, 3, 2, 11, 1800, 8))
    result = rank_weaknesses(df)
    assert len(result) == 1
    assert result.iloc[0]["z_score"] == 0.0
    assert result.iloc[0]["rank"] == 1


# ---------------------------------------------------------------------------
# Multiple ops mixed
# ---------------------------------------------------------------------------

def test_all_four_ops_ranked():
    # Use different sample counts per op to break ties so every band gets a
    # unique weakness_score and ranks 1-8 are all distinct.
    df = _df(
        _band("add", 2,  11, 2, 11, 1000,  5),
        _band("add", 12, 21, 2, 11, 2000, 10),
        _band("sub", 2,  11, 2, 11, 1200, 15),
        _band("sub", 12, 21, 2, 11, 2400, 20),
        _band("mul", 2,  3,  2, 11, 1500, 25),
        _band("mul", 4,  5,  2, 11, 3000, 30),
        _band("div", 2,  3,  2, 11, 1800, 35),
        _band("div", 4,  5,  2, 11, 3600, 40),
    )
    result = rank_weaknesses(df)
    assert len(result) == 8
    assert set(result["op"].unique()) == {"add", "sub", "mul", "div"}
    assert set(result["rank"]) == set(range(1, 9))


def test_weakness_score_sign():
    """Bands slower than the op mean have positive weakness_score."""
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),  # fast
        _band("add", 12, 21, 2, 11, 2000, 10),  # slow
    )
    result = rank_weaknesses(df)
    fast = result[result["avg_latency_ms"] == 1000].iloc[0]
    slow = result[result["avg_latency_ms"] == 2000].iloc[0]
    assert slow["weakness_score"] > 0
    assert fast["weakness_score"] < 0
