"""Per-op latency bands with latency cleaning, EWMA recency weighting, and p90.

Three improvements over a plain mean:
  Latency cleaning  — drops sub-300ms and blur-flagged attempts; caps at LATENCY_CAP_MS
  EWMA weighting    — recent attempts count more (half-life = HALF_LIFE_DAYS)
  p90 latency       — 90th-percentile tail-latency alongside the weighted mean
"""
from __future__ import annotations

import logging

import duckdb
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

MIN_SAMPLES = 3
LATENCY_CAP_MS = 15_000     # winsorise stalls instead of dropping them
HALF_LIFE_DAYS = 30.0       # EWMA decay half-life in days

_BAND_CONFIG: dict[str, dict] = {
    "add": {"a_col": "a",     "b_col": "b",      "a_width": 10, "b_width": 10, "a_min": 2, "a_max": 100, "b_min": 2, "b_max": 100},
    "sub": {"a_col": "b",     "b_col": "answer", "a_width": 10, "b_width": 10, "a_min": 2, "a_max": 100, "b_min": 2, "b_max": 100},
    "mul": {"a_col": "a",     "b_col": "b",      "a_width":  1, "b_width": 10, "a_min": 2, "a_max":  12, "b_min": 2, "b_max": 100},
    "div": {"a_col": "b",     "b_col": "answer", "a_width":  1, "b_width": 10, "a_min": 2, "a_max":  12, "b_min": 2, "b_max": 100},
}

_EMPTY = pd.DataFrame(columns=[
    "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
    "avg_latency_ms", "p90_latency_ms", "sample_count", "mis_entry_rate",
])


def _clean_latencies(df: pd.DataFrame) -> pd.DataFrame:
    """Remove impossible/contaminated latencies and cap stalls.

    Drops:
      - latency_ms < 300 (bot-speed / data error)
      - problems with n_blur > 0 (tab-switch during solve)
      - problems from sessions where is_clean = False (abandoned runs)
    Caps:
      - latency_ms > LATENCY_CAP_MS is winsorised to LATENCY_CAP_MS (slow → still counts)
    """
    keep = (
        (df["latency_ms"] >= 300)
        & (df.get("n_blur", pd.Series(0, index=df.index)).fillna(0) == 0)
        & (df.get("is_clean", pd.Series(True, index=df.index)).fillna(True) != False)
    )
    df = df[keep].copy()
    df["latency_ms"] = df["latency_ms"].clip(upper=LATENCY_CAP_MS)
    return df


# Keep for backward-compat with existing test imports
def _mad_filter(df: pd.DataFrame) -> pd.DataFrame:
    """Legacy alias — calls _clean_latencies."""
    return _clean_latencies(df)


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


def compute_latency_bands(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    mode: str | None = "ranked",
) -> pd.DataFrame:
    """
    Returns a DataFrame of per-op operand-difficulty latency bands for one user.

    Pipeline:
      1. Fetch solved problems from ranked sessions (or all when mode=None)
      2. Clean latencies: drop bad, cap stalls
      3. Assign EWMA weights based on recency
      4. Bin operands into fixed-width difficulty buckets
      5. Aggregate: EWMA-weighted geometric mean + p90 + count + mis_entry_rate
      6. Drop bands below MIN_SAMPLES

    Columns:
        op              — 'add' | 'sub' | 'mul' | 'div'
        band_a_min/max  — lower/upper bound of first operand bucket (inclusive)
        band_b_min/max  — lower/upper bound of second operand bucket (inclusive)
        avg_latency_ms  — EWMA-weighted geometric mean latency
        p90_latency_ms  — 90th-percentile latency
        sample_count    — problems in this band after cleaning
        mis_entry_rate  — fraction of problems with mis_entry = True
    """
    mode_filter = "AND s.mode = ?" if mode is not None else ""
    params = [user_id] + ([mode] if mode is not None else [])

    df: pd.DataFrame = duck.execute(
        f"""
        SELECT p.op, p.a, p.b, p.answer, p.latency_ms, s.started_at,
               COALESCE(p.n_blur, 0)   AS n_blur,
               COALESCE(s.is_clean, true) AS is_clean,
               COALESCE(p.mis_entry, false) AS mis_entry
        FROM   problems p
        JOIN   sessions s ON p.session_id = s.id
        WHERE  p.user_id = ?
          AND  p.solved  = true
          AND  p.latency_ms IS NOT NULL
          {mode_filter}
        """,
        params,
    ).df()

    if df.empty:
        return _EMPTY.copy()

    df = _clean_latencies(df)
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

        # Geometric mean via log-space weighted average
        op_df["_log_lat"] = np.log(op_df["latency_ms"])
        op_df["_w_log_lat"] = op_df["_log_lat"] * op_df["_weight"]

        band_cols = ["band_a_min", "band_a_max", "band_b_min", "band_b_max"]
        agg = (
            op_df.groupby(band_cols)
            .agg(
                _sum_w_log_lat=("_w_log_lat",    "sum"),
                _sum_w=        ("_weight",        "sum"),
                p90_latency_ms=("latency_ms",     _p90),
                sample_count=  ("latency_ms",     "count"),
                mis_entry_rate=("mis_entry",      "mean"),
            )
            .reset_index()
        )
        agg["avg_latency_ms"] = np.exp(agg["_sum_w_log_lat"] / agg["_sum_w"])
        agg = agg.drop(columns=["_sum_w_log_lat", "_sum_w"])
        agg["op"] = op
        parts.append(agg[agg["sample_count"] >= MIN_SAMPLES])

    if not parts:
        return _EMPTY.copy()

    result = pd.concat(parts, ignore_index=True)
    return result[[
        "op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
        "avg_latency_ms", "p90_latency_ms", "sample_count", "mis_entry_rate",
    ]]
