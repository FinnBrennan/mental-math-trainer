"""User performance baseline for ranking weakness bands."""
from __future__ import annotations

from dataclasses import dataclass

import duckdb
import numpy as np


@dataclass
class UserBaseline:
    target_ms: float          # 25th-percentile latency across all ranked solved problems
    mean_ms: float            # mean ranked latency
    problems_per_game: float  # median problems per clean ranked session
    total_problems: int       # total ranked solved problems (denominator for band share)


_FALLBACK = UserBaseline(
    target_ms=2000.0,
    mean_ms=3500.0,
    problems_per_game=25.0,
    total_problems=1,
)


def compute_baseline(
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
) -> UserBaseline:
    """Compute UserBaseline from DuckDB for a given user.

    Uses only ranked, clean sessions so practice drills don't pollute the target.
    Falls back to conservative defaults when data is insufficient.
    """
    row = duck.execute(
        """
        SELECT
            percentile_cont(0.25) WITHIN GROUP (ORDER BY p.latency_ms)   AS target_ms,
            avg(p.latency_ms)                                             AS mean_ms,
            count(*)                                                      AS total_problems
        FROM problems p
        JOIN sessions s ON p.session_id = s.id
        WHERE s.user_id = ?
          AND s.mode = 'ranked'
          AND p.solved = true
          AND p.latency_ms IS NOT NULL
          AND p.latency_ms >= 300
        """,
        [user_id],
    ).fetchone()

    if row is None or row[2] is None or row[2] == 0:
        return _FALLBACK

    target_ms, mean_ms, total_problems = row
    if target_ms is None or mean_ms is None:
        return _FALLBACK

    # Median problems per clean ranked session
    ppg_row = duck.execute(
        """
        SELECT median(problem_count)
        FROM (
            SELECT s.id, count(*) AS problem_count
            FROM sessions s
            JOIN problems p ON p.session_id = s.id
            WHERE s.user_id = ?
              AND s.mode = 'ranked'
              AND COALESCE(s.is_clean, true) = true
              AND p.solved = true
            GROUP BY s.id
        )
        """,
        [user_id],
    ).fetchone()

    problems_per_game = float(ppg_row[0]) if ppg_row and ppg_row[0] else 25.0

    return UserBaseline(
        target_ms=float(target_ms),
        mean_ms=float(mean_ms),
        problems_per_game=problems_per_game,
        total_problems=int(total_problems),
    )
