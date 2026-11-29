"""Per-op latency bands with MAD outlier filtering, EWMA recency weighting, and p90.

Three upgrades over a plain mean:
  MAD filtering  — drops distracted/outlier response times before aggregating
  EWMA weighting — recent attempts count more (half-life = HALF_LIFE_DAYS)
  p90 latency    — 90th-percentile tail-latency alongside the weighted mean
"""
from __future__ import annotations

import logging

import duckdb
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

MIN_SAMPLES = 3
MAD_THRESHOLD = 3.0    # problems with |latency - median| > threshold * MAD are dropped
HALF_LIFE_DAYS = 30.0  # EWMA decay half-life in days

_BAND_CONFIG: dict[str, dict] = {
    "add": {"a_col": "a",     "b_col": "b",      "a_width": 10, "b_width": 10, "a_min": 2, "a_max": 100, "b_min": 2, "b_max": 100},
    "sub": {"a_col": "b",     "b_col": "answer", "a_width": 10, "b_width": 10, "a_min": 2, "a_max": 100, "b_min": 2, "b_max": 100},
    "mul": {"a_col": "a",     "b_col": "b",      "a_width":  2, "b_width": 10, "a_min": 2, "a_max":  12, "b_min": 2, "b_max": 100},
    "div": {"a_col": "b",     "b_col": "answer", "a_width":  2, "b_width": 10, "a_min": 2, "a_max":  12, "b_min": 2, "b_max": 100},
}

_EMPTY = pd.DataFrame(columns=[
    "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
    "avg_latency_ms", "p90_latency_ms", "sample_count",
])


def _mad_filter(df: pd.DataFrame) -> pd.DataFrame:
    """Remove per-op latency outliers using Median Absolute Deviation.

    Problems where |latency - median| > MAD_THRESHOLD * MAD are dropped.
    When MAD == 0 (all latencies identical) nothing is filtered.
    """
    median = df.groupby("op")["latency_ms"].transform("median")
    mad = df.groupby("op")["latency_ms"].transform(
        lambda x: (x - x.median()).abs().median()
    )
    keep = (mad == 0) | (np.abs(df["latency_ms"] - median) <= MAD_THRESHOLD * mad)
    return df[keep].copy()


def _ewma_weights(started_at: pd.Series) -> pd.Series:
    """Exponential decay weights — most-recent problem has weight 1, older decays.

    Falls back to equal weights if timestamps are unavailable or unparseable.
    """
    if started_at.isna().all():
        return pd.Series(np.ones(len(started_at)), index=started_at.index)
    try:
        ts = pd.to_datetime(started_at, utc=True)
        age_days = (ts.max() - ts).dt.total_seconds() / 86400.0
        age_days = age_days.fillna(0.0)
        return np.exp(-np.log(2) / HALF_LIFE_DAYS * age_days)
    except Exception:
        logger.warning("EWMA weight computation failed, falling back to equal weights", exc_info=True)
        return pd.Series(np.ones(len(started_at)), index=started_at.index)


def _p90(x: pd.Series) -> float:
    return float(np.percentile(x, 90))


def compute_latency_bands(duck: duckdb.DuckDBPyConnection, user_id: str) -> pd.DataFrame:
    """
    Returns a DataFrame of per-op operand-difficulty latency bands for one user.

    Pipeline:
      1. Fetch solved problems joined with session timestamps
      2. MAD-filter outlier latencies per op
      3. Assign EWMA weights based on recency (half-life = HALF_LIFE_DAYS days)
      4. Bin operands into fixed-width difficulty buckets
      5. Aggregate: EWMA-weighted mean + p90 tail latency + count
      6. Drop bands below MIN_SAMPLES

    Columns:
        op              — 'add' | 'sub' | 'mul' | 'div'
        band_a_min/max  — lower/upper bound of first operand bucket (inclusive)
        band_b_min/max  — lower/upper bound of second operand bucket (inclusive)
        avg_latency_ms  — EWMA-weighted mean latency
        p90_latency_ms  — 90th-percentile latency (tail-risk measure)
        sample_count    — problems in this band after outlier filtering
    """
    df: pd.DataFrame = duck.execute(
        """
        SELECT p.op, p.a, p.b, p.answer, p.latency_ms, s.started_at
        FROM   problems p
        JOIN   sessions s ON p.session_id = s.id
        WHERE  p.user_id = ?
          AND  p.solved  = true
          AND  p.latency_ms IS NOT NULL
        """,
        [user_id],
    ).df()

    if df.empty:
        return _EMPTY.copy()

    df = _mad_filter(df)
    if df.empty:
        return _EMPTY.copy()

    df["_weight"] = _ewma_weights(df["started_at"])

    parts: list[pd.DataFrame] = []

    for op, cfg in _BAND_CONFIG.items():
        op_df = df[df["op"] == op].copy()
        if op_df.empty:
            continue

        val_a = op_df[cfg["a_col"]].clip(cfg["a_min"], cfg["a_max"])
        val_b = op_df[cfg["b_col"]].clip(cfg["b_min"], cfg["b_max"])

        op_df["band_a_min"] = ((val_a - cfg["a_min"]) // cfg["a_width"]) * cfg["a_width"] + cfg["a_min"]
        op_df["band_b_min"] = ((val_b - cfg["b_min"]) // cfg["b_width"]) * cfg["b_width"] + cfg["b_min"]
        op_df["band_a_max"] = (op_df["band_a_min"] + cfg["a_width"] - 1).clip(upper=cfg["a_max"])
        op_df["band_b_max"] = (op_df["band_b_min"] + cfg["b_width"] - 1).clip(upper=cfg["b_max"])

        op_df["_w_lat"] = op_df["latency_ms"] * op_df["_weight"]

        band_cols = ["band_a_min", "band_a_max", "band_b_min", "band_b_max"]
        agg = (
            op_df.groupby(band_cols)
            .agg(
                _sum_w_lat=("_w_lat",     "sum"),
                _sum_w=    ("_weight",    "sum"),
                _sum_lat=  ("latency_ms", "sum"),
                p90_latency_ms=("latency_ms", _p90),
                sample_count=  ("latency_ms", "count"),
            )
            .reset_index()
        )
        agg["avg_latency_ms"] = np.where(
            agg["_sum_w"] > 0,
            agg["_sum_w_lat"] / agg["_sum_w"],
            agg["_sum_lat"] / agg["sample_count"],
        )
        agg = agg.drop(columns=["_sum_w_lat", "_sum_w", "_sum_lat"])
        agg["op"] = op
        parts.append(agg[agg["sample_count"] >= MIN_SAMPLES])

    if not parts:
        return _EMPTY.copy()

    result = pd.concat(parts, ignore_index=True)
    return result[[
        "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
        "avg_latency_ms", "p90_latency_ms", "sample_count",
    ]]
