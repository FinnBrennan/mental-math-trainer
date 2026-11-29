"""Thompson Sampling drill selector.

Each weakness band is a Beta-distributed arm:
  alpha = 1 + count(sessions where user was still struggling on this band)
  beta  = 1 + count(sessions where user showed improvement on this band)

Higher theta ~ Beta(alpha, beta) → arm is more likely to be selected for drilling.
New arms start at Beta(1, 1) = uniform (pure exploration until data accumulates).

Reward definition (called from update_arms after each session):
  still struggling: latency >= band.avg_latency_ms          → alpha += 1
  improved:         latency <  band.avg_latency_ms * 0.9    → beta  += 1
"""
from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd

from ..features.latency_bands import _BAND_CONFIG

# A problem must improve by at least this fraction to count as "improved"
_IMPROVE_THRESHOLD = 0.9


def select_drills(
    ranked: pd.DataFrame,
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    n: int = 4,
    rng: np.random.Generator | None = None,
) -> pd.DataFrame:
    """Select top-n weakness bands using Thompson Sampling.

    Returns top-n rows from ranked, sorted by sampled theta descending.
    All original columns (op, band_*, avg_latency_ms, rank, …) are preserved.
    """
    if ranked.empty or n <= 0:
        return ranked.head(0)

    if rng is None:
        rng = np.random.default_rng()

    arms = duck.execute(
        "SELECT op, band_a_min, band_b_min, alpha, beta FROM ts_arms WHERE user_id = ?",
        [user_id],
    ).df()

    df = ranked.merge(arms, on=["op", "band_a_min", "band_b_min"], how="left")
    df["alpha"] = df["alpha"].fillna(1.0)
    df["beta"]  = df["beta"].fillna(1.0)

    df["_theta"] = rng.beta(df["alpha"].to_numpy(), df["beta"].to_numpy())
    top = df.nlargest(min(n, len(df)), "_theta").drop(columns=["_theta", "alpha", "beta"])
    return top.reset_index(drop=True)


def update_arms(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    session_id: str,
    band_avgs: pd.DataFrame,
) -> None:
    """Update arm states from observed outcomes in session_id.

    For each solved problem in the session that falls into a known band:
      latency >= band.avg_latency_ms              → alpha += 1 (still struggling)
      latency <  band.avg_latency_ms * threshold  → beta  += 1 (improving)
    """
    if band_avgs.empty:
        return

    probs = duck.execute(
        """
        SELECT op, a, b, answer, latency_ms
        FROM   problems
        WHERE  session_id = ?
          AND  solved      = true
          AND  latency_ms IS NOT NULL
        """,
        [session_id],
    ).df()

    if probs.empty:
        return

    assignments = []
    for _, row in probs.iterrows():
        cfg = _BAND_CONFIG.get(row["op"])
        if cfg is None:
            continue
        val_a = max(cfg["a_min"], min(cfg["a_max"], row[cfg["a_col"]]))
        val_b = max(cfg["b_min"], min(cfg["b_max"], row[cfg["b_col"]]))
        band_a_min = int(((val_a - cfg["a_min"]) // cfg["a_width"]) * cfg["a_width"] + cfg["a_min"])
        band_b_min = int(((val_b - cfg["b_min"]) // cfg["b_width"]) * cfg["b_width"] + cfg["b_min"])
        assignments.append({
            "op": row["op"],
            "band_a_min": band_a_min,
            "band_b_min": band_b_min,
            "latency_ms": float(row["latency_ms"]),
        })

    if not assignments:
        return

    asgn = pd.DataFrame(assignments)
    merged = asgn.merge(
        band_avgs[["op", "band_a_min", "band_b_min", "avg_latency_ms"]],
        on=["op", "band_a_min", "band_b_min"],
        how="inner",
    )
    if merged.empty:
        return

    merged["_still_weak"] = (merged["latency_ms"] >= merged["avg_latency_ms"]).astype(int)
    merged["_improved"]   = (merged["latency_ms"] < merged["avg_latency_ms"] * _IMPROVE_THRESHOLD).astype(int)

    outcomes = (
        merged.groupby(["op", "band_a_min", "band_b_min"])
        .agg(d_alpha=("_still_weak", "sum"), d_beta=("_improved", "sum"))
        .reset_index()
    )

    for _, o in outcomes.iterrows():
        op         = o["op"]
        band_a_min = int(o["band_a_min"])
        band_b_min = int(o["band_b_min"])
        d_alpha    = float(o["d_alpha"])
        d_beta     = float(o["d_beta"])

        existing = duck.execute(
            """
            SELECT alpha, beta, n_trials FROM ts_arms
            WHERE user_id = ? AND op = ? AND band_a_min = ? AND band_b_min = ?
            """,
            [user_id, op, band_a_min, band_b_min],
        ).fetchone()

        if existing:
            duck.execute(
                """
                UPDATE ts_arms
                SET alpha = ?, beta = ?, n_trials = ?, updated_at = now()
                WHERE user_id = ? AND op = ? AND band_a_min = ? AND band_b_min = ?
                """,
                [existing[0] + d_alpha, existing[1] + d_beta,
                 existing[2] + int(d_alpha + d_beta),
                 user_id, op, band_a_min, band_b_min],
            )
        else:
            duck.execute(
                """
                INSERT INTO ts_arms
                    (user_id, op, band_a_min, band_b_min, alpha, beta, n_trials, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, now())
                """,
                [user_id, op, band_a_min, band_b_min,
                 1.0 + d_alpha, 1.0 + d_beta, int(d_alpha + d_beta)],
            )
