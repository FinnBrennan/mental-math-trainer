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
        form_score,
        floor_score,
        prev_floor_score,
        warmup_score_1_3,
        warmup_score_4_6,
        warmup_score_7p,
        fatigue_lat_q1_ms,
        fatigue_lat_q2_ms,
        fatigue_lat_q3_ms,
        fatigue_lat_q4_ms,
        mis_entry_pct,
        total_keystrokes,
        left_out_count,
        best_session_id,
        points_on_table,
        computed_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, now())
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
        form_score         = EXCLUDED.form_score,
        floor_score        = EXCLUDED.floor_score,
        prev_floor_score   = EXCLUDED.prev_floor_score,
        warmup_score_1_3   = EXCLUDED.warmup_score_1_3,
        warmup_score_4_6   = EXCLUDED.warmup_score_4_6,
        warmup_score_7p    = EXCLUDED.warmup_score_7p,
        fatigue_lat_q1_ms  = EXCLUDED.fatigue_lat_q1_ms,
        fatigue_lat_q2_ms  = EXCLUDED.fatigue_lat_q2_ms,
        fatigue_lat_q3_ms  = EXCLUDED.fatigue_lat_q3_ms,
        fatigue_lat_q4_ms  = EXCLUDED.fatigue_lat_q4_ms,
        mis_entry_pct      = EXCLUDED.mis_entry_pct,
        total_keystrokes   = EXCLUDED.total_keystrokes,
        left_out_count     = EXCLUDED.left_out_count,
        best_session_id    = EXCLUDED.best_session_id,
        points_on_table    = EXCLUDED.points_on_table,
        computed_at        = EXCLUDED.computed_at
"""


@dataclass
class ProfileStats:
    user_id: str
    sessions_played: int              # ranked clean sessions
    best_score: int                   # max score across ranked sessions
    avg_score: float                  # mean score across ranked sessions
    problems_played: int              # total ranked clean solved problems
    avg_latency_ms: float             # geometric mean latency across all ranked clean problems
    target_ms: float                  # 25th-percentile latency (personal target)
    problems_per_game: float          # median problems per clean ranked session
    sessions_last_7d: int             # ranked sessions in last 7 days
    latency_7d_ago_ms: float | None   # avg latency from 7+ days ago (for trend)
    form_score: float | None          # median of last 5 clean sessions
    floor_score: float | None         # worst of last 10 clean sessions
    prev_floor_score: float | None    # worst of runs 2-11 (for "was X" label)
    warmup_score_1_3: float | None    # avg score for 1st-3rd session of day
    warmup_score_4_6: float | None    # avg score for 4th-6th session of day
    warmup_score_7p: float | None     # avg score for 7th+ session of day
    fatigue_lat_q1_ms: float | None   # median latency in first 30s of game
    fatigue_lat_q2_ms: float | None   # median latency 30-60s
    fatigue_lat_q3_ms: float | None   # median latency 60-90s
    fatigue_lat_q4_ms: float | None   # median latency 90s+
    mis_entry_pct: float | None       # overall mis-entry rate (% of problems)
    total_keystrokes: int | None      # total keystrokes in clean ranked sessions
    left_out_count: int | None        # ranked sessions that failed is_clean
    best_session_id: str | None       # session with highest score
    points_on_table: float | None     # extra pts/game if hitting target_ms speed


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

    # Form: median of last 5 clean sessions
    form_row = duck.execute(
        """
        SELECT median(score) FROM (
            SELECT score FROM sessions
            WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
            ORDER BY started_at DESC
            LIMIT 5
        )
        """,
        [user_id],
    ).fetchone()
    form_score = round(float(form_row[0]), 1) if form_row and form_row[0] is not None else None

    # Floor: worst of last 10 clean sessions; prev_floor: worst of sessions 2-11
    floor_rows = duck.execute(
        """
        SELECT score FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
        ORDER BY started_at DESC
        LIMIT 11
        """,
        [user_id],
    ).fetchall()
    scores_last_11 = [r[0] for r in floor_rows]
    floor_score = float(min(scores_last_11[:10])) if len(scores_last_11) >= 1 else None
    prev_floor_score = float(min(scores_last_11[1:11])) if len(scores_last_11) >= 2 else None

    # Warmup: avg score by session rank within day
    warmup_row = duck.execute(
        """
        WITH day_ranks AS (
            SELECT score,
                   ROW_NUMBER() OVER (
                       PARTITION BY date_trunc('day', started_at)
                       ORDER BY started_at
                   ) AS day_rank
            FROM sessions
            WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
        )
        SELECT
            avg(CASE WHEN day_rank BETWEEN 1 AND 3 THEN score END),
            avg(CASE WHEN day_rank BETWEEN 4 AND 6 THEN score END),
            avg(CASE WHEN day_rank >= 7 THEN score END)
        FROM day_ranks
        """,
        [user_id],
    ).fetchone()
    warmup_score_1_3 = round(float(warmup_row[0]), 1) if warmup_row and warmup_row[0] is not None else None
    warmup_score_4_6 = round(float(warmup_row[1]), 1) if warmup_row and warmup_row[1] is not None else None
    warmup_score_7p  = round(float(warmup_row[2]), 1) if warmup_row and warmup_row[2] is not None else None

    # Fatigue: median latency by game-time quartile
    fatigue_row = duck.execute(
        """
        SELECT
            median(CASE WHEN p.shown_ms < 30000  THEN p.latency_ms END),
            median(CASE WHEN p.shown_ms BETWEEN 30000 AND 59999 THEN p.latency_ms END),
            median(CASE WHEN p.shown_ms BETWEEN 60000 AND 89999 THEN p.latency_ms END),
            median(CASE WHEN p.shown_ms >= 90000 THEN p.latency_ms END)
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND s.is_clean = true
          AND p.latency_ms BETWEEN 300 AND 15000
          AND COALESCE(p.n_blur, 0) = 0
        """,
        [user_id],
    ).fetchone()
    fatigue_lat_q1_ms = round(float(fatigue_row[0]), 1) if fatigue_row and fatigue_row[0] else None
    fatigue_lat_q2_ms = round(float(fatigue_row[1]), 1) if fatigue_row and fatigue_row[1] else None
    fatigue_lat_q3_ms = round(float(fatigue_row[2]), 1) if fatigue_row and fatigue_row[2] else None
    fatigue_lat_q4_ms = round(float(fatigue_row[3]), 1) if fatigue_row and fatigue_row[3] else None

    # Mis-entry rate: fraction of problems with mis_entry=true
    mis_row = duck.execute(
        """
        SELECT avg(CAST(COALESCE(p.mis_entry, false) AS INT)) * 100
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND s.is_clean = true
          AND p.latency_ms BETWEEN 300 AND 15000
        """,
        [user_id],
    ).fetchone()
    mis_entry_pct = round(float(mis_row[0]), 1) if mis_row and mis_row[0] is not None else None

    # Total keystrokes in clean ranked sessions
    ks_row = duck.execute(
        """
        SELECT sum(COALESCE(p.n_keystrokes, 0))
        FROM problems p
        JOIN sessions s ON s.id = p.session_id
        WHERE p.user_id = ?
          AND s.mode = 'ranked'
          AND s.is_clean = true
        """,
        [user_id],
    ).fetchone()
    total_keystrokes = int(ks_row[0]) if ks_row and ks_row[0] else None

    # Left-out count: ranked sessions that are not clean
    lo_row = duck.execute(
        """
        SELECT count(*) FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND is_clean = false
        """,
        [user_id],
    ).fetchone()
    left_out_count = int(lo_row[0]) if lo_row else 0

    # Best session id (highest score)
    best_sid_row = duck.execute(
        """
        SELECT id FROM sessions
        WHERE user_id = ? AND mode = 'ranked' AND is_clean = true
        ORDER BY score DESC
        LIMIT 1
        """,
        [user_id],
    ).fetchone()
    best_session_id = str(best_sid_row[0]) if best_sid_row else None

    # Points on table: extra problems/game if the user hit their p25 target speed
    points_on_table: float | None = None
    if avg_latency_ms > 0 and target_ms > 0 and target_ms < avg_latency_ms:
        pts = (120 / (target_ms / 1000)) - (120 / (avg_latency_ms / 1000))
        points_on_table = round(pts, 1)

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
        form_score        = form_score,
        floor_score       = floor_score,
        prev_floor_score  = prev_floor_score,
        warmup_score_1_3  = warmup_score_1_3,
        warmup_score_4_6  = warmup_score_4_6,
        warmup_score_7p   = warmup_score_7p,
        fatigue_lat_q1_ms = fatigue_lat_q1_ms,
        fatigue_lat_q2_ms = fatigue_lat_q2_ms,
        fatigue_lat_q3_ms = fatigue_lat_q3_ms,
        fatigue_lat_q4_ms = fatigue_lat_q4_ms,
        mis_entry_pct     = mis_entry_pct,
        total_keystrokes  = total_keystrokes,
        left_out_count    = left_out_count,
        best_session_id   = best_session_id,
        points_on_table   = points_on_table,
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
            stats.form_score,
            stats.floor_score,
            stats.prev_floor_score,
            stats.warmup_score_1_3,
            stats.warmup_score_4_6,
            stats.warmup_score_7p,
            stats.fatigue_lat_q1_ms,
            stats.fatigue_lat_q2_ms,
            stats.fatigue_lat_q3_ms,
            stats.fatigue_lat_q4_ms,
            stats.mis_entry_pct,
            stats.total_keystrokes,
            stats.left_out_count,
            stats.best_session_id,
            stats.points_on_table,
        ),
    )
    logger.info("upserted profile_stats for user %s", user_id)
    return True
