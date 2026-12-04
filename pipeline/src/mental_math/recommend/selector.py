"""Latency-posterior drill selector.

Replaces Beta-Bernoulli Thompson Sampling with sampling from the latency
posterior: for each band, sample a log-latency from Normal(log_mean, log_sd/√n_eff)
and convert back to a sampled points_lost. Pick top-n by sampled points_lost.

This explores uncertain bands and exploits confident weak ones without maintaining
separate α/β state per band.

The ts_arms table is kept for backward-compat but no longer written or read.
TODO: drop ts_arms after 2026-12-11 (one week post-deploy).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import duckdb
import numpy as np
import pandas as pd

from ..features.latency_bands import _BAND_CONFIG

# A problem must improve by at least this fraction to count as "improved" (legacy)
_IMPROVE_THRESHOLD = 0.9

# Maintenance slot: re-surface a band that has past points_lost > median
# and hasn't been seen in the last N days
_MAINTENANCE_DAYS = 3


def select_drills(
    ranked: pd.DataFrame,
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    n: int = 4,
    rng: np.random.Generator | None = None,
) -> pd.DataFrame:
    """Select top-n weakness bands using latency-posterior Thompson Sampling.

    For each band, samples a log-latency from N(log(avg), sqrt(1/sample_count))
    and picks the top-n by sampled points_lost.

    3 slots filled by sampled priority, 1 slot filled by maintenance band
    (past median points_lost, unseen for >MAINTENANCE_DAYS days).

    Returns top-n rows from ranked, sorted by priority descending.
    All original columns are preserved.
    """
    if ranked.empty or n <= 0:
        return ranked.head(0)

    if rng is None:
        rng = np.random.default_rng()

    df = ranked.copy()

    # Latency-posterior sampling: perturb log(avg_latency_ms) by uncertainty
    log_avg = np.log(df["avg_latency_ms"].clip(lower=1).to_numpy())
    n_eff   = df["sample_count"].clip(lower=1).to_numpy().astype(float)
    # Uncertainty in log-mean ∝ 1/√n_eff (larger sample → tighter posterior)
    log_sd  = 1.0 / np.sqrt(n_eff)
    sampled_log = rng.normal(log_avg, log_sd)
    sampled_lat = np.exp(sampled_log)

    # Recompute sampled points_lost using the same share/mean_ms structure
    if "share" in df.columns and "excess_ms" in df.columns and "points_lost" in df.columns:
        target_ms = (df["avg_latency_ms"] - df["excess_ms"]).median()
        mean_ms   = max(df["avg_latency_ms"].mean(), 1.0)
        ppg       = 25.0  # reasonable default; exact value doesn't affect ordering
        sampled_excess = np.maximum(0, sampled_lat - target_ms)
        sampled_priority = df["share"].to_numpy() * ppg * sampled_excess / mean_ms * df["confidence"].to_numpy()
    else:
        # Fallback: use sampled latency directly as the sort key
        sampled_priority = sampled_lat * df.get("confidence", pd.Series(1.0, index=df.index)).to_numpy()

    df["_sampled_priority"] = sampled_priority

    # Determine maintenance slot: a band with above-median points_lost unseen recently
    maintenance_idx = None
    if n > 1 and "points_lost" in df.columns:
        seen_bands = _get_recently_seen_bands(duck, user_id, days=_MAINTENANCE_DAYS)
        median_pl  = df["points_lost"].median()
        maintenance_pool = df[
            (df["points_lost"] >= median_pl)
            & ~df.set_index(["op", "band_a_min", "band_b_min"]).index.isin(seen_bands)
        ] if seen_bands else df[df["points_lost"] >= median_pl]
        if not maintenance_pool.empty:
            maintenance_idx = maintenance_pool.index[0]

    n_sampled = n - (1 if maintenance_idx is not None else 0)
    top = df.nlargest(min(n_sampled, len(df)), "_sampled_priority")

    if maintenance_idx is not None and maintenance_idx not in top.index:
        top = pd.concat([top, df.loc[[maintenance_idx]]])

    top = top.head(n)
    drop_cols = ["_sampled_priority"]
    return top.drop(columns=[c for c in drop_cols if c in top.columns]).reset_index(drop=True)


def _get_recently_seen_bands(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    days: int,
) -> set[tuple]:
    """Return (op, band_a_min, band_b_min) tuples seen in recent sessions."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    rows = duck.execute(
        """
        SELECT DISTINCT op, band_a_min, band_b_min
        FROM band_history
        WHERE user_id = ? AND computed_at >= ?
        """,
        [user_id, cutoff],
    ).fetchall()
    return {(r[0], r[1], r[2]) for r in rows}


def update_arms(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    session_id: str,
    band_avgs: pd.DataFrame,
) -> None:
    """Legacy: no longer updates arm states. Kept for API compatibility.

    The latency-posterior selector doesn't use ts_arms. This function is a
    no-op so callers that still invoke it don't break.

    TODO: remove once upsert.py stops calling it.
    """
    pass
