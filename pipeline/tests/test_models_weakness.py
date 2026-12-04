"""Tests for the weakness ranking model."""
from __future__ import annotations

import pandas as pd

from mental_math.features.baseline import UserBaseline
from mental_math.models import rank_weaknesses


def _baseline(target_ms=500.0, mean_ms=1500.0, ppg=25.0, total=100):
    return UserBaseline(target_ms=target_ms, mean_ms=mean_ms,
                        problems_per_game=ppg, total_problems=total)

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
        _band("add", 12, 21, 2, 11, 2000, 10),  # slowest → highest excess → rank 1
        _band("add", 22, 31, 2, 11, 1500, 10),
    )
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500))
    top = result[result["rank"] == 1].iloc[0]
    assert top["band_a_min"] == 12
    assert top["avg_latency_ms"] == 2000


def test_rank_sorted_ascending():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 2000, 10),
        _band("add", 22, 31, 2, 11, 1500, 10),
    )
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500))
    ranks = result["rank"].tolist()
    assert ranks == sorted(ranks)


def test_ranks_are_unique_when_scores_differ():
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 10),
        _band("add", 12, 21, 2, 11, 1500, 10),
        _band("add", 22, 31, 2, 11, 2000, 10),
    )
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500))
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


def test_uniformly_slow_op_ranks_highly_by_points_lost():
    """A uniformly slow op ranks highly if it costs the most points, even with z_score=0.

    Old behavior: uniform mul (z=0) would rank behind a spread-out add band.
    New behavior: mul at 5000ms has high excess (above target), so it ranks high.
    """
    df = _df(
        # add: 1000 vs 3000 — spread within op
        _band("add", 2,  11, 2, 11, 1000, 20),
        _band("add", 12, 21, 2, 11, 3000, 20),
        # mul: uniform at 5000ms — no z-score spread, but very slow
        _band("mul", 2, 3, 2, 11, 5000, 20),
        _band("mul", 4, 5, 2, 11, 5000, 20),
    )
    # target_ms=500 → mul bands have excess=4500, add(3000)=2500, add(1000)=500
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500, mean_ms=3500))
    top2_ops = set(result.head(2)["op"])
    # mul bands (highest excess) should dominate top 2
    assert "mul" in top2_ops


def test_frequent_moderate_beats_rare_very_slow():
    """A frequent moderately-slow band outranks a rare very-slow band when
    share × excess is larger."""
    df = _df(
        _band("add", 2,  11, 2, 11, 2000, 50),   # frequent, moderately slow
        _band("add", 12, 21, 2, 11, 8000,  3),   # rare, very slow
    )
    # With target_ms=500, mean_ms=3000, ppg=25:
    #   frequent: share=50/53≈0.943, excess=1500, points_lost≈0.943*25*1500/3000=11.8
    #   rare:     share=3/53≈0.057,  excess=7500, points_lost≈0.057*25*7500/3000=3.6
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500, mean_ms=3000))
    rank1 = result[result["rank"] == 1].iloc[0]
    assert rank1["avg_latency_ms"] == 2000  # frequent band wins


def test_zero_excess_gives_zero_points_lost():
    """A band at or below target_ms has excess=0 and points_lost=0."""
    df = _df(
        _band("add", 2, 11, 2, 11, 800, 20),
    )
    result = rank_weaknesses(df, baseline=_baseline(target_ms=1000))
    assert result.iloc[0]["excess_ms"] == 0.0
    assert result.iloc[0]["points_lost"] == 0.0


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
    """A somewhat-slow band with 1 sample should not beat a band with more
    samples at the same latency, because confidence shrinks the 1-sample priority."""
    # Both slow at 2000ms, but different sample counts
    df = _df(
        _band("add", 2,  11, 2, 11, 1000, 20),
        _band("add", 12, 21, 2, 11, 2000,  1),  # slow, 1 sample → low confidence
        _band("add", 22, 31, 2, 11, 2000, 20),  # slow, confident
    )
    # target_ms=500 → both 2000ms bands have same excess and share proportion;
    # the confident one wins due to confidence multiplier
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500))
    rank1 = result[result["rank"] == 1].iloc[0]
    assert rank1["band_a_min"] == 22  # confident band wins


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
    # Different latencies → different excess → distinct priorities → ranks 1-8 all distinct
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
    result = rank_weaknesses(df, baseline=_baseline(target_ms=500))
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
