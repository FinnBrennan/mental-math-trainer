"""Per-number latency grid for the weak spots heatmap panel.

Computes median latency for each operand value (2-12) per operation and writes
the result as a JSONB array to the number_grid_stats table.

Grid layout (matches Profile v2 design):
  × row: columns 2-12 = multiplier (a column for mul op)
  + row: columns 2-12 = addend    (b column for add op)
  - row: columns 2-12 = subtrahend (b column for sub op)
  / row: columns 2-12 = divisor   (b column for div op)

Also stores carry/borrow cost per cell for the sub-band breakdown shown on click.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import duckdb
import numpy as np
import psycopg

logger = logging.getLogger(__name__)

_MIN_SAMPLES = 3
_UPSERT_SQL = """
    INSERT INTO number_grid_stats (user_id, grid, computed_at)
    VALUES (%s, %s, now())
    ON CONFLICT (user_id) DO UPDATE SET
        grid        = EXCLUDED.grid,
        computed_at = EXCLUDED.computed_at
"""


def _geomean(vals: list[float]) -> float | None:
    arr = [v for v in vals if v and v > 0]
    if not arr:
        return None
    return float(np.exp(np.mean(np.log(arr))))


def build_number_grid_stats(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
) -> list[dict[str, Any]]:
    """Return a list of per-(op, number) latency dicts for the heatmap grid."""
    rows: list[dict[str, Any]] = []

    # --- multiplication: by multiplier (a), 2-12 ---
    mul_data = duck.execute(
        """
        SELECT p.a AS number,
               list(p.latency_ms ORDER BY p.latency_ms) AS lats,
               count(*) AS sample_count
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND p.op = 'mul'
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.a BETWEEN 2 AND 12
        GROUP BY p.a
        HAVING count(*) >= ?
        ORDER BY p.a
        """,
        [user_id, _MIN_SAMPLES],
    ).fetchall()

    for number, lats, sample_count in mul_data:
        gm = _geomean(lats)
        if gm is None:
            continue
        rows.append({
            "op": "mul",
            "number": int(number),
            "avg_latency_ms": round(gm, 1),
            "sample_count": int(sample_count),
        })

    # --- addition: by addend (b), 2-12, with carry breakdown ---
    add_data = duck.execute(
        """
        SELECT p.b AS number,
               list(p.latency_ms ORDER BY p.latency_ms)                              AS lats,
               list(CASE WHEN COALESCE(p.carry, false) THEN p.latency_ms END
                    ORDER BY p.latency_ms)                                            AS carry_lats,
               list(CASE WHEN NOT COALESCE(p.carry, false) THEN p.latency_ms END
                    ORDER BY p.latency_ms)                                            AS no_carry_lats,
               count(*)                                                               AS sample_count
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND p.op = 'add'
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.b BETWEEN 2 AND 12
        GROUP BY p.b
        HAVING count(*) >= ?
        ORDER BY p.b
        """,
        [user_id, _MIN_SAMPLES],
    ).fetchall()

    for number, lats, carry_lats, no_carry_lats, sample_count in add_data:
        gm = _geomean(lats)
        if gm is None:
            continue
        entry: dict[str, Any] = {
            "op": "add",
            "number": int(number),
            "avg_latency_ms": round(gm, 1),
            "sample_count": int(sample_count),
        }
        gm_carry = _geomean([v for v in (carry_lats or []) if v])
        gm_no_carry = _geomean([v for v in (no_carry_lats or []) if v])
        if gm_carry:
            entry["carry_avg_ms"] = round(gm_carry, 1)
        if gm_no_carry:
            entry["no_carry_avg_ms"] = round(gm_no_carry, 1)
        rows.append(entry)

    # --- subtraction: by subtrahend (b), 2-12, with borrow breakdown ---
    sub_data = duck.execute(
        """
        SELECT p.b AS number,
               list(p.latency_ms ORDER BY p.latency_ms)                               AS lats,
               list(CASE WHEN COALESCE(p.carry, false) THEN p.latency_ms END
                    ORDER BY p.latency_ms)                                             AS borrow_lats,
               list(CASE WHEN NOT COALESCE(p.carry, false) THEN p.latency_ms END
                    ORDER BY p.latency_ms)                                             AS no_borrow_lats,
               count(*)                                                                AS sample_count
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND p.op = 'sub'
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.b BETWEEN 2 AND 12
        GROUP BY p.b
        HAVING count(*) >= ?
        ORDER BY p.b
        """,
        [user_id, _MIN_SAMPLES],
    ).fetchall()

    for number, lats, borrow_lats, no_borrow_lats, sample_count in sub_data:
        gm = _geomean(lats)
        if gm is None:
            continue
        entry = {
            "op": "sub",
            "number": int(number),
            "avg_latency_ms": round(gm, 1),
            "sample_count": int(sample_count),
        }
        gm_borrow = _geomean([v for v in (borrow_lats or []) if v])
        gm_no_borrow = _geomean([v for v in (no_borrow_lats or []) if v])
        if gm_borrow:
            entry["borrow_avg_ms"] = round(gm_borrow, 1)
        if gm_no_borrow:
            entry["no_borrow_avg_ms"] = round(gm_no_borrow, 1)
        rows.append(entry)

    # --- division: by divisor (b), 2-12 ---
    div_data = duck.execute(
        """
        SELECT p.b AS number,
               list(p.latency_ms ORDER BY p.latency_ms) AS lats,
               count(*) AS sample_count
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND p.op = 'div'
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.b BETWEEN 2 AND 12
        GROUP BY p.b
        HAVING count(*) >= ?
        ORDER BY p.b
        """,
        [user_id, _MIN_SAMPLES],
    ).fetchall()

    for number, lats, sample_count in div_data:
        gm = _geomean(lats)
        if gm is None:
            continue
        rows.append({
            "op": "div",
            "number": int(number),
            "avg_latency_ms": round(gm, 1),
            "sample_count": int(sample_count),
        })

    return rows


async def upsert_number_grid_stats(
    duck: duckdb.DuckDBPyConnection,
    pg_conn: psycopg.AsyncConnection,
    user_id: str,
) -> bool:
    """Compute and write number grid stats for user_id to Postgres.

    Returns True if a row was upserted, False if no data existed.
    """
    grid = build_number_grid_stats(duck, user_id)
    if not grid:
        logger.debug("no grid stats for user %s (no ranked clean problems)", user_id)
        return False

    await pg_conn.execute(_UPSERT_SQL, (user_id, json.dumps(grid)))
    logger.info("upserted number_grid_stats for user %s (%d cells)", user_id, len(grid))
    return True
