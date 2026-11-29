"""Orchestrate weakness computation → Thompson Sampling selection → Postgres upsert."""
from __future__ import annotations

import logging

import duckdb
import psycopg

from ..features.latency_bands import compute_latency_bands
from ..models.weakness import rank_weaknesses
from .selector import select_drills, update_arms

logger = logging.getLogger(__name__)

_UPSERT_SQL = """
    INSERT INTO user_weaknesses
        (user_id, rank, op, band_a_min, band_a_max,
         band_b_min, band_b_max, avg_latency_ms, sample_count, computed_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (user_id, rank) DO UPDATE SET
        op             = EXCLUDED.op,
        band_a_min     = EXCLUDED.band_a_min,
        band_a_max     = EXCLUDED.band_a_max,
        band_b_min     = EXCLUDED.band_b_min,
        band_b_max     = EXCLUDED.band_b_max,
        avg_latency_ms = EXCLUDED.avg_latency_ms,
        sample_count   = EXCLUDED.sample_count,
        computed_at    = EXCLUDED.computed_at
"""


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

    # Update TS arm states before selecting so this session's outcomes influence
    # the current recommendation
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

    rows = top.to_dict("records")
    for pg_rank, row in enumerate(rows, 1):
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
            ),
        )

    logger.info("upserted %d weakness rows for user %s", n, user_id)
    return n
