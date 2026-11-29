"""Orchestrate weakness computation → Thompson Sampling selection → Postgres upsert."""
from __future__ import annotations

import logging

import duckdb
import pandas as pd
import psycopg

from ..features.latency_bands import compute_latency_bands
from ..models.weakness import rank_weaknesses
from .selector import select_drills, update_arms

logger = logging.getLogger(__name__)

_UPSERT_SQL = """
    INSERT INTO user_weaknesses
        (user_id, rank, op, band_a_min, band_a_max,
         band_b_min, band_b_max, avg_latency_ms, sample_count,
         improvement_pct, computed_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (user_id, rank) DO UPDATE SET
        op              = EXCLUDED.op,
        band_a_min      = EXCLUDED.band_a_min,
        band_a_max      = EXCLUDED.band_a_max,
        band_b_min      = EXCLUDED.band_b_min,
        band_b_max      = EXCLUDED.band_b_max,
        avg_latency_ms  = EXCLUDED.avg_latency_ms,
        sample_count    = EXCLUDED.sample_count,
        improvement_pct = EXCLUDED.improvement_pct,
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
) -> dict[tuple, float | None]:
    """Return improvement_pct per band vs each band's earliest recorded baseline.

    improvement_pct = (baseline_avg - current_avg) / baseline_avg * 100
    Positive = got faster.  None = no prior baseline (first observation).
    """
    if bands.empty:
        return {}

    baselines = duck.execute(
        """
        SELECT op, band_a_min, band_b_min, avg_latency_ms
        FROM (
            SELECT op, band_a_min, band_b_min, avg_latency_ms,
                   row_number() OVER (PARTITION BY op, band_a_min, band_b_min
                                      ORDER BY computed_at ASC) AS rn
            FROM band_history
            WHERE user_id = ?
        ) t
        WHERE rn = 1
        """,
        [user_id],
    ).df()

    result: dict[tuple, float | None] = {}
    for _, row in bands.iterrows():
        key = (row["op"], int(row["band_a_min"]), int(row["band_b_min"]))
        match = baselines[
            (baselines["op"] == key[0]) &
            (baselines["band_a_min"] == key[1]) &
            (baselines["band_b_min"] == key[2])
        ]
        if match.empty:
            result[key] = None
            continue
        baseline = float(match.iloc[0]["avg_latency_ms"])
        current  = float(row["avg_latency_ms"])
        if baseline <= 0:
            result[key] = None
        else:
            pct = (baseline - current) / baseline * 100.0
            # Only record improvement if this isn't the baseline snapshot itself
            # (i.e., there's at least one prior row in history)
            count = duck.execute(
                """
                SELECT count(*) FROM band_history
                WHERE user_id = ? AND op = ? AND band_a_min = ? AND band_b_min = ?
                """,
                [user_id, key[0], key[1], key[2]],
            ).fetchone()[0]
            result[key] = round(pct, 1) if count > 0 else None

    return result


async def upsert_weaknesses(
    duck: duckdb.DuckDBPyConnection,
    pg_conn: psycopg.AsyncConnection,
    user_id: str,
    session_id: str | None = None,
) -> int:
    """Compute weakness bands, pick top-4 via Thompson Sampling, write to Postgres.

    Args:
        duck:       DuckDB connection with the ingested problems.
        pg_conn:    Async Postgres connection (service-role; writes user_weaknesses).
        user_id:    The user to compute for.
        session_id: If provided, update TS arm states from this session's outcomes.

    Returns:
        Number of rows written to Postgres (0–4).
    """
    bands = compute_latency_bands(duck, user_id)
    if bands.empty:
        return 0

    ranked = rank_weaknesses(bands)

    # Compute improvement before snapshotting so the baseline query sees only
    # prior snapshots, not the one we're about to add
    improvement = _compute_improvement(duck, user_id, bands)

    # Snapshot current band averages for future improvement tracking
    _snapshot_band_history(duck, user_id, bands)

    # Update TS arm states so this session's outcomes influence the recommendation
    if session_id is not None:
        update_arms(duck, user_id, session_id, bands)

    top = select_drills(ranked, duck, user_id, n=4)
    n = len(top)
    if n == 0:
        return 0

    # Remove stale ranks (previous run may have had more bands than we have now)
    await pg_conn.execute(
        "DELETE FROM user_weaknesses WHERE user_id = %s AND rank > %s",
        (user_id, n),
    )

    # Order #1–#4 by worst avg latency so the hardest band is always first
    rows = top.sort_values("avg_latency_ms", ascending=False).to_dict("records")
    for pg_rank, row in enumerate(rows, 1):
        key = (row["op"], int(row["band_a_min"]), int(row["band_b_min"]))
        imp = improvement.get(key)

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
                imp,
            ),
        )

    logger.info("upserted %d weakness rows for user %s", n, user_id)
    return n
