"""Weakness ranking: scores each latency band by expected points lost per ranked game."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features.baseline import UserBaseline

# Bayesian shrinkage constant — a band with this many samples gets 50% weight.
_K = 5

# Estimated cost (ms) of a mis-entry: extra keystrokes cost ~3.6s measured against
# clean attempts (6.1s vs 2.5s average latency for mis-entry vs clean).
_MIS_ENTRY_COST_MS = 3600

_EXTRA_COLS = ["z_score", "confidence", "weakness_score", "rank",
               "share", "excess_ms", "points_lost", "priority"]


def rank_weaknesses(
    bands: pd.DataFrame,
    baseline: UserBaseline | None = None,
) -> pd.DataFrame:
    """
    Score and rank each latency band by expected points lost per ranked game.

    Input: output of ``compute_latency_bands`` — columns:
        op, band_a_min, band_a_max, band_b_min, band_b_max,
        avg_latency_ms, p90_latency_ms, sample_count, mis_entry_rate

    Output: same rows with added columns, sorted by rank ascending:
        z_score        — legacy: how many std-devs above the per-op mean (kept for compat)
        confidence     — sample_count / (sample_count + K); shrinks noisy bands
        weakness_score — legacy: z_score * confidence (kept for compat)
        share          — this band's fraction of total ranked problems
        excess_ms      — avg_latency_ms above target_ms, plus mis_entry penalty
        points_lost    — share * problems_per_game * excess_ms / mean_ms
        priority       — points_lost * confidence
        rank           — 1 = biggest weakness (sorted by priority desc)
    """
    if bands.empty:
        return bands.assign(**{c: pd.Series(dtype=float) for c in _EXTRA_COLS})

    df = bands.copy()
    if "p90_latency_ms" not in df.columns:
        df["p90_latency_ms"] = np.nan
    if "mis_entry_rate" not in df.columns:
        df["mis_entry_rate"] = 0.0

    # --- legacy z-score (kept for compatibility) ---
    mu    = df.groupby("op")["avg_latency_ms"].transform("mean")
    sigma = df.groupby("op")["avg_latency_ms"].transform("std", ddof=0).fillna(0)
    df["z_score"] = np.where(sigma == 0, 0.0, (df["avg_latency_ms"] - mu) / sigma)

    df["confidence"] = df["sample_count"] / (df["sample_count"] + _K)
    df["weakness_score"] = df["z_score"] * df["confidence"]

    # --- points-lost ranking ---
    if baseline is None:
        from ..features.baseline import _FALLBACK
        baseline = _FALLBACK

    total_ranked = max(df["sample_count"].sum(), 1)
    df["share"] = df["sample_count"] / total_ranked

    mis_rate = df.get("mis_entry_rate", pd.Series(0.0, index=df.index)).fillna(0.0)
    excess = (df["avg_latency_ms"] - baseline.target_ms).clip(lower=0)
    df["excess_ms"] = excess + mis_rate * _MIS_ENTRY_COST_MS

    mean_ms = max(baseline.mean_ms, 1.0)
    df["points_lost"] = (
        df["share"] * baseline.problems_per_game * df["excess_ms"] / mean_ms
    )

    df["priority"] = df["points_lost"] * df["confidence"]

    # rank=1 is the worst (highest priority)
    df["rank"] = (
        df["priority"]
        .rank(method="min", ascending=False, na_option="bottom")
        .astype(int)
    )

    col_order = [
        "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
        "avg_latency_ms", "p90_latency_ms", "sample_count",
        "z_score", "confidence", "weakness_score",
        "share", "excess_ms", "points_lost", "priority", "rank",
    ]
    # Include mis_entry_rate if present
    if "mis_entry_rate" in df.columns:
        col_order.insert(8, "mis_entry_rate")

    return df[[c for c in col_order if c in df.columns]].sort_values("rank").reset_index(drop=True)
