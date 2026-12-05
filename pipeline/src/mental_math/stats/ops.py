"""Per-operation aggregated stats for the profile analytics panels.

Computes and upserts to op_stats table:
  - think_p90_ms / type_p90_ms: 90th-percentile think and type times
  - carry_cost_ms / borrow_cost_ms: extra time when carry/borrow present
  - mis_entry_pct: fraction of problems with mis_entry=true
  - early_avg_ms: geometric mean latency in first 10 clean sessions
  - current_avg_ms: geometric mean latency in last 10 clean sessions

Drives "where the time goes", "mis-entries", and "improving" panels.
"""
from __future__ import annotations

import logging

import duckdb
import numpy as np
import psycopg

logger = logging.getLogger(__name__)

_MIN_PROBLEMS = 5

_UPSERT_SQL = """
    INSERT INTO op_stats (
        user_id, op,
        think_p90_ms, type_p90_ms,
        carry_cost_ms, borrow_cost_ms,
        mis_entry_pct,
        early_avg_ms, current_avg_ms,
        computed_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (user_id, op) DO UPDATE SET
        think_p90_ms   = EXCLUDED.think_p90_ms,
        type_p90_ms    = EXCLUDED.type_p90_ms,
        carry_cost_ms  = EXCLUDED.carry_cost_ms,
        borrow_cost_ms = EXCLUDED.borrow_cost_ms,
        mis_entry_pct  = EXCLUDED.mis_entry_pct,
        early_avg_ms   = EXCLUDED.early_avg_ms,
        current_avg_ms = EXCLUDED.current_avg_ms,
        computed_at    = EXCLUDED.computed_at
"""


def build_op_stats(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
) -> list[dict]:
    """Compute per-op stats from clean ranked problems in DuckDB."""
    # Gather all relevant problems with think/type/carry/mis_entry
    df = duck.execute(
        """
        SELECT p.op, p.latency_ms, p.think_ms, p.type_ms,
               COALESCE(p.carry, false)     AS carry,
               COALESCE(p.mis_entry, false) AS mis_entry,
               s.started_at,
               row_number() OVER (
                   PARTITION BY p.user_id
                   ORDER BY s.started_at
               ) AS problem_seq
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.solved = true
        ORDER BY s.started_at, p.seq
        """,
        [user_id],
    ).df()

    if df.empty:
        return []

    # Early/current session split: get the first and last 10 clean session ids
    session_ids = duck.execute(
        """
        SELECT id FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND COALESCE(is_clean, true) = true
        ORDER BY started_at
        """,
        [user_id],
    ).fetchall()
    all_sids = [r[0] for r in session_ids]
    early_sids = set(all_sids[:10])
    current_sids = set(all_sids[-10:])

    df_early = duck.execute(
        """
        SELECT p.op, p.latency_ms
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.solved = true
          AND s.id IN (SELECT unnest(?))
        """,
        [user_id, list(early_sids)],
    ).df() if early_sids else df.iloc[0:0][["op", "latency_ms"]]

    df_current = duck.execute(
        """
        SELECT p.op, p.latency_ms
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND COALESCE(s.is_clean, true) = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
          AND p.solved = true
          AND s.id IN (SELECT unnest(?))
        """,
        [user_id, list(current_sids)],
    ).df() if current_sids else df.iloc[0:0][["op", "latency_ms"]]

    results = []
    for op in ("add", "sub", "mul", "div"):
        op_df = df[df["op"] == op]
        if len(op_df) < _MIN_PROBLEMS:
            continue

        # think/type p90
        think_vals = op_df["think_ms"].dropna().values
        type_vals = op_df["type_ms"].dropna().values
        think_p90 = round(float(np.percentile(think_vals, 90)), 1) if len(think_vals) >= 3 else None
        type_p90 = round(float(np.percentile(type_vals, 90)), 1) if len(type_vals) >= 3 else None

        # carry/borrow cost (add/sub only)
        carry_cost = None
        borrow_cost = None
        if op == "add":
            carry_rows = op_df[op_df["carry"] == True]["latency_ms"]
            no_carry_rows = op_df[op_df["carry"] == False]["latency_ms"]
            if len(carry_rows) >= 3 and len(no_carry_rows) >= 3:
                carry_cost = round(
                    float(np.exp(np.mean(np.log(carry_rows.clip(lower=1))))) -
                    float(np.exp(np.mean(np.log(no_carry_rows.clip(lower=1))))),
                    1,
                )
        elif op == "sub":
            borrow_rows = op_df[op_df["carry"] == True]["latency_ms"]
            no_borrow_rows = op_df[op_df["carry"] == False]["latency_ms"]
            if len(borrow_rows) >= 3 and len(no_borrow_rows) >= 3:
                borrow_cost = round(
                    float(np.exp(np.mean(np.log(borrow_rows.clip(lower=1))))) -
                    float(np.exp(np.mean(np.log(no_borrow_rows.clip(lower=1))))),
                    1,
                )

        # mis-entry rate
        mis_pct = round(float(op_df["mis_entry"].mean()) * 100, 1) if len(op_df) >= _MIN_PROBLEMS else None

        # early vs current geometric mean
        def geomean(series):
            vals = series.dropna().values
            vals = vals[(vals > 0)]
            return round(float(np.exp(np.mean(np.log(vals)))), 1) if len(vals) >= 3 else None

        early_avg = geomean(df_early[df_early["op"] == op]["latency_ms"]) if not df_early.empty else None
        current_avg = geomean(df_current[df_current["op"] == op]["latency_ms"]) if not df_current.empty else None

        results.append({
            "op": op,
            "think_p90_ms": think_p90,
            "type_p90_ms": type_p90,
            "carry_cost_ms": carry_cost,
            "borrow_cost_ms": borrow_cost,
            "mis_entry_pct": mis_pct,
            "early_avg_ms": early_avg,
            "current_avg_ms": current_avg,
        })

    return results


async def upsert_op_stats(
    duck: duckdb.DuckDBPyConnection,
    pg_conn: psycopg.AsyncConnection,
    user_id: str,
) -> int:
    """Compute and write op stats for user_id to Postgres.

    Returns the number of op rows upserted (0-4).
    """
    stats = build_op_stats(duck, user_id)
    if not stats:
        logger.debug("no op stats for user %s", user_id)
        return 0

    for row in stats:
        await pg_conn.execute(
            _UPSERT_SQL,
            (
                user_id,
                row["op"],
                row["think_p90_ms"],
                row["type_p90_ms"],
                row["carry_cost_ms"],
                row["borrow_cost_ms"],
                row["mis_entry_pct"],
                row["early_avg_ms"],
                row["current_avg_ms"],
            ),
        )

    logger.info("upserted op_stats for user %s (%d ops)", user_id, len(stats))
    return len(stats)
