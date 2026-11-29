"""Weakness ranking: scores each latency band by how slow the user is relative to
their own per-op baseline, weighted by sample confidence."""
from __future__ import annotations

import numpy as np
import pandas as pd

# Bayesian shrinkage constant — a band with this many samples gets 50% weight.
# Raise to be more conservative about flagging low-sample bands as weaknesses.
_K = 5

_EXTRA_COLS = ["z_score", "confidence", "weakness_score", "rank"]


def rank_weaknesses(bands: pd.DataFrame) -> pd.DataFrame:
    """
    Score and rank each latency band as a weakness.

    Input: output of ``compute_latency_bands`` — columns:
        op, band_a_min, band_a_max, band_b_min, band_b_max,
        avg_latency_ms, p90_latency_ms, sample_count

    Output: same rows with four added columns, sorted rank ascending:
        z_score        — how many std-devs above the per-op mean this band is
        confidence     — sample_count / (sample_count + K); shrinks noisy bands
        weakness_score — z_score * confidence; the primary sort key
        rank           — 1 = biggest weakness
    """
    if bands.empty:
        return bands.assign(**{c: pd.Series(dtype=float) for c in _EXTRA_COLS})

    df = bands.copy()
    if "p90_latency_ms" not in df.columns:
        df["p90_latency_ms"] = np.nan

    # z-score within each op so mul/div don't dominate just because they're
    # slower in absolute terms
    mu    = df.groupby("op")["avg_latency_ms"].transform("mean")
    sigma = df.groupby("op")["avg_latency_ms"].transform("std", ddof=0).fillna(0)
    df["z_score"] = np.where(sigma == 0, 0.0, (df["avg_latency_ms"] - mu) / sigma)

    df["confidence"] = df["sample_count"] / (df["sample_count"] + _K)
    df["weakness_score"] = df["z_score"] * df["confidence"]

    # rank=1 is the worst (highest score); NaN scores sink to the bottom
    df["rank"] = (
        df["weakness_score"]
        .rank(method="min", ascending=False, na_option="bottom")
        .astype(int)
    )

    col_order = [
        "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
        "avg_latency_ms", "p90_latency_ms", "sample_count", "z_score", "confidence",
        "weakness_score", "rank",
    ]
    return df[col_order].sort_values("rank").reset_index(drop=True)
