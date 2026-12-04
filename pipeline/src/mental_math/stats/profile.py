"""Profile stats: aggregate per-user lifetime and recent performance metrics.

Written to Postgres profile_stats table after each session via upsert_profile_stats().
Provides the data the profile page reads without requiring the client to run
complex aggregates over sessions/problems directly.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import duckdb
import psycopg

logger = logging.getLogger(__name__)

_UPSERT_SQL = """
    INSERT INTO profile_stats (
        user_id,
        sessions_played,
        best_score,
        avg_score,
        problems_played,
        avg_latency_ms,
        target_ms,
        problems_per_game,
        sessions_last_7d,
        latency_7d_ago_ms,
        computed_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
    ON CONFLICT (user_id) DO UPDATE SET
        sessions_played    = EXCLUDED.sessions_played,
        best_score         = EXCLUDED.best_score,
        avg_score          = EXCLUDED.avg_score,
        problems_played    = EXCLUDED.problems_played,
        avg_latency_ms     = EXCLUDED.avg_latency_ms,
        target_ms          = EXCLUDED.target_ms,
        problems_per_game  = EXCLUDED.problems_per_game,
        sessions_last_7d   = EXCLUDED.sessions_last_7d,
        latency_7d_ago_ms  = EXCLUDED.latency_7d_ago_ms,
        computed_at        = EXCLUDED.computed_at
"""


@dataclass
class ProfileStats:
    user_id: str
    sessions_played: int        # ranked clean sessions
    best_score: int             # max score across ranked sessions
    avg_score: float            # mean score across ranked sessions
    problems_played: int        # total ranked clean solved problems
    avg_latency_ms: float       # geometric mean latency across all ranked clean problems
    target_ms: float            # 25th-percentile latency (personal target)
    problems_per_game: float    # median problems per clean ranked session
    sessions_last_7d: int       # ranked sessions in last 7 days
    latency_7d_ago_ms: float | None   # avg latency from 7+ days ago (for trend)


def build_profile_stats(duck: duckdb.DuckDBPyConnection, user_id: str) -> ProfileStats | None:
    """Compute profile stats from DuckDB for the given user.

    Returns None if the user has no ranked clean sessions.
    """
    # Overall ranked session stats
    session_stats = duck.execute(
        """
        SELECT
            count(*)                    AS sessions_played,
            max(score)                  AS best_score,
            avg(score)                  AS avg_score
        FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
        """,
        [user_id],
    ).fetchone()

    if not session_stats or session_stats[0] == 0:
        return None

    sessions_played = int(session_stats[0])
    best_score      = int(session_stats[1]) if session_stats[1] is not None else 0
    avg_score       = float(session_stats[2]) if session_stats[2] is not None else 0.0

    # Ranked clean problems — geometric mean latency and total count
    prob_stats = duck.execute(
        """
        SELECT
            count(*)                    AS problems_played,
            exp(avg(ln(p.latency_ms)))  AS geomean_latency,
            percentile_cont(0.25) WITHIN GROUP (ORDER BY p.latency_ms) AS p25
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND s.is_clean = true
          AND p.latency_ms IS NOT NULL
          AND p.latency_ms >= 300
          AND p.latency_ms <= 15000
          AND COALESCE(p.n_blur, 0) = 0
        """,
        [user_id],
    ).fetchone()

    problems_played = int(prob_stats[0]) if prob_stats and prob_stats[0] else 0
    avg_latency_ms  = float(prob_stats[1]) if prob_stats and prob_stats[1] else 0.0
    target_ms       = float(prob_stats[2]) if prob_stats and prob_stats[2] else avg_latency_ms

    # Median problems per clean session
    ppg_row = duck.execute(
        """
        SELECT median(cnt) AS ppg
        FROM (
            SELECT session_id, count(*) AS cnt
            FROM problems p
            JOIN sessions s ON s.id = p.session_id
            WHERE p.user_id = ? AND s.mode = 'ranked' AND s.is_clean = true
              AND p.latency_ms IS NOT NULL AND p.latency_ms >= 300 AND p.latency_ms <= 15000
            GROUP BY session_id
        ) sub
        """,
        [user_id],
    ).fetchone()
    problems_per_game = float(ppg_row[0]) if ppg_row and ppg_row[0] else float(problems_played)

    # Sessions in last 7 days
    s7d_row = duck.execute(
        """
        SELECT count(*) FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
          AND started_at >= now() - interval '7 days'
        """,
        [user_id],
    ).fetchone()
    sessions_last_7d = int(s7d_row[0]) if s7d_row else 0

    # Latency from 7+ days ago (for trend arrow on profile)
    old_latency_row = duck.execute(
        """
        SELECT exp(avg(ln(p.latency_ms)))
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND s.is_clean = true
          AND s.started_at <= now() - interval '7 days'
          AND p.latency_ms IS NOT NULL
          AND p.latency_ms >= 300
          AND p.latency_ms <= 15000
          AND COALESCE(p.n_blur, 0) = 0
        """,
        [user_id],
    ).fetchone()
    latency_7d_ago_ms = float(old_latency_row[0]) if old_latency_row and old_latency_row[0] else None

    return ProfileStats(
        user_id           = user_id,
        sessions_played   = sessions_played,
        best_score        = best_score,
        avg_score         = round(avg_score, 1),
        problems_played   = problems_played,
        avg_latency_ms    = round(avg_latency_ms, 1),
        target_ms         = round(target_ms, 1),
        problems_per_game = round(problems_per_game, 1),
        sessions_last_7d  = sessions_last_7d,
        latency_7d_ago_ms = round(latency_7d_ago_ms, 1) if latency_7d_ago_ms else None,
    )


async def upsert_profile_stats(
    duck: duckdb.DuckDBPyConnection,
    pg_conn: psycopg.AsyncConnection,
    user_id: str,
) -> bool:
    """Compute and write profile stats for user_id to Postgres.

    Returns True if a row was upserted, False if no data existed.
    """
    stats = build_profile_stats(duck, user_id)
    if stats is None:
        logger.debug("no profile stats for user %s (no ranked clean sessions)", user_id)
        return False

    await pg_conn.execute(
        _UPSERT_SQL,
        (
            stats.user_id,
            stats.sessions_played,
            stats.best_score,
            stats.avg_score,
            stats.problems_played,
            stats.avg_latency_ms,
            stats.target_ms,
            stats.problems_per_game,
            stats.sessions_last_7d,
            stats.latency_7d_ago_ms,
        ),
    )
    logger.info("upserted profile_stats for user %s", user_id)
    return True
