"""Orchestrate weakness computation → selection → Postgres upsert."""
from __future__ import annotations

import logging

import duckdb
import pandas as pd
import psycopg

from ..features.baseline import compute_baseline
from ..features.latency_bands import compute_latency_bands
from ..models.weakness import rank_weaknesses
from .selector import select_drills

logger = logging.getLogger(__name__)

_UPSERT_SQL = """
    INSERT INTO user_weaknesses
        (user_id, rank, op, band_a_min, band_a_max,
         band_b_min, band_b_max, avg_latency_ms, sample_count,
         improvement_pct, baseline_avg_ms, computed_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (user_id, rank) DO UPDATE SET
        op              = EXCLUDED.op,
        band_a_min      = EXCLUDED.band_a_min,
        band_a_max      = EXCLUDED.band_a_max,
        band_b_min      = EXCLUDED.band_b_min,
        band_b_max      = EXCLUDED.band_b_max,
        avg_latency_ms  = EXCLUDED.avg_latency_ms,
        sample_count    = EXCLUDED.sample_count,
        improvement_pct = EXCLUDED.improvement_pct,
        baseline_avg_ms = EXCLUDED.baseline_avg_ms,
        computed_at     = EXCLUDED.computed_at
"""


def _snapshot_band_history(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    bands: pd.DataFrame,
) -> None:
    """Append the current band averages to band_history for improvement tracking."""
    for _, row in bands.iterrows():
        duck.execute(
            """
            INSERT INTO band_history (user_id, op, band_a_min, band_b_min,
                                      avg_latency_ms, sample_count, computed_at)
            VALUES (?, ?, ?, ?, ?, ?, now())
            """,
            [user_id, row["op"], int(row["band_a_min"]), int(row["band_b_min"]),
             float(row["avg_latency_ms"]), int(row["sample_count"])],
        )


def _compute_improvement(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
    bands: pd.DataFrame,
) -> dict[tuple, tuple[float | None, float | None]]:
    """Return (improvement_pct, baseline_avg_ms) per band vs a stable baseline.

    Uses the most recent snapshot at least 7 days old, falling back to the
    oldest available snapshot.  improvement_pct > 0 = got faster.
    Both values None on first observation.
    """
    if bands.empty:
        return {}

    prev = duck.execute(
        """
        SELECT op, band_a_min, band_b_min, avg_latency_ms
        FROM (
            SELECT op, band_a_min, band_b_min, avg_latency_ms, computed_at,
                   row_number() OVER (
                       PARTITION BY op, band_a_min, band_b_min
                       ORDER BY
                           -- prefer snapshots ≥7 days old; among those, pick most recent
                           CASE WHEN computed_at <= now() - interval '7 days' THEN 0 ELSE 1 END,
                           computed_at DESC
                   ) AS rn
            FROM band_history
            WHERE user_id = ?
        ) t
        WHERE rn = 1
        """,
        [user_id],
    ).df()

    result: dict[tuple, tuple[float | None, float | None]] = {}
    for _, row in bands.iterrows():
        key = (row["op"], int(row["band_a_min"]), int(row["band_b_min"]))
        match = prev[
            (prev["op"] == key[0]) &
            (prev["band_a_min"] == key[1]) &
            (prev["band_b_min"] == key[2])
        ]
        if match.empty:
            result[key] = (None, None)
            continue
        baseline = float(match.iloc[0]["avg_latency_ms"])
        current  = float(row["avg_latency_ms"])
        if baseline <= 0:
            result[key] = (None, None)
        else:
            pct = (baseline - current) / baseline * 100.0
            result[key] = (round(pct, 1), round(baseline, 1))

    return result


async def upsert_weaknesses(
    duck: duckdb.DuckDBPyConnection,
    pg_conn: psycopg.AsyncConnection,
    user_id: str,
    session_id: str | None = None,
) -> int:
    """Compute weakness bands, pick top-4 via latency-posterior sampling, write to Postgres.

    Args:
        duck:       DuckDB connection with the ingested problems.
        pg_conn:    Async Postgres connection (service-role; writes user_weaknesses).
        user_id:    The user to compute for.
        session_id: Unused (kept for API compat; arm updates removed in v0.2).

    Returns:
        Number of rows written to Postgres (0–4).
    """
    bands = compute_latency_bands(duck, user_id)
    if bands.empty:
        return 0

    baseline = compute_baseline(duck, user_id)
    ranked = rank_weaknesses(bands, baseline=baseline)

    # Compute improvement before snapshotting so the baseline query sees only
    # prior snapshots, not the one we're about to add
    improvement = _compute_improvement(duck, user_id, bands)

    # Snapshot current band averages for future improvement tracking
    _snapshot_band_history(duck, user_id, bands)

    top = select_drills(ranked, duck, user_id, n=4)
    n = len(top)
    if n == 0:
        return 0

    # Remove stale ranks
    await pg_conn.execute(
        "DELETE FROM user_weaknesses WHERE user_id = %s AND rank > %s",
        (user_id, n),
    )

    # Order by priority descending so the band that costs the most points is first
    sort_col = "priority" if "priority" in top.columns else "avg_latency_ms"
    rows = top.sort_values(sort_col, ascending=False).to_dict("records")
    for pg_rank, row in enumerate(rows, 1):
        key = (row["op"], int(row["band_a_min"]), int(row["band_b_min"]))
        imp_pct, baseline_avg = improvement.get(key, (None, None))

        await pg_conn.execute(
            _UPSERT_SQL,
            (
                user_id,
                pg_rank,
                row["op"],
                int(row["band_a_min"]),
                int(row["band_a_max"]),
                int(row["band_b_min"]),
                int(row["band_b_max"]),
                float(row["avg_latency_ms"]),
                int(row["sample_count"]),
                imp_pct,
                baseline_avg,
            ),
        )

    logger.info("upserted %d weakness rows for user %s", n, user_id)
    return n
