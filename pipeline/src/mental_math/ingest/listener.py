"""Postgres LISTEN → DuckDB ingest pipeline."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

import duckdb
import psycopg
from psycopg.rows import dict_row

from ..recommend.upsert import upsert_weaknesses
from ..stats.grid import upsert_number_grid_stats
from ..stats.ops import upsert_op_stats
from ..stats.profile import upsert_profile_stats
from .store import (
    ensure_schema,
    is_backfilled,
    mark_backfilled,
    update_session_is_clean,
    write_problems,
    write_session,
)

logger = logging.getLogger(__name__)

CHANNEL = "new_session"
_RECONCILE_INTERVAL_S = 300  # re-check for missed sessions every 5 min

_SESSION_COLS = """
    id, user_id, mode, ruleset, score, duration_s,
    started_at, seed, app_version, settings, client_meta
"""

_SESSION_BY_ID = f"SELECT {_SESSION_COLS} FROM public.sessions WHERE id = %s"
_SESSIONS_BY_USER = f"SELECT {_SESSION_COLS} FROM public.sessions WHERE user_id = %s ORDER BY started_at"
_PROBLEMS_BY_SESSION = """
    SELECT id, session_id, user_id, seq, op, a, b, answer,
           shown_ms, solved_ms, latency_ms, keystrokes
    FROM public.problems
    WHERE session_id = %s
    ORDER BY seq
"""
_ALL_PROBLEMS_BY_USER = """
    SELECT p.id, p.session_id, p.user_id, p.seq, p.op, p.a, p.b, p.answer,
           p.shown_ms, p.solved_ms, p.latency_ms, p.keystrokes
    FROM public.problems p
    JOIN public.sessions s ON p.session_id = s.id
    WHERE s.user_id = %s
    ORDER BY p.session_id, p.seq
"""
# Sessions from the last N days present in Postgres but not yet in DuckDB
_MISSING_SESSIONS_SQL = """
    SELECT s.id, s.user_id
    FROM public.sessions s
    WHERE s.started_at > now() - interval '{days} days'
      AND NOT EXISTS (SELECT 1 FROM (VALUES {placeholders}) AS d(id) WHERE d.id = s.id::text)
"""


async def _write_is_clean_to_pg(
    conn: psycopg.AsyncConnection,
    duck: duckdb.DuckDBPyConnection,
    session_id: str,
) -> None:
    """Read is_clean from DuckDB and write it back to the Postgres sessions row."""
    row = duck.execute(
        "SELECT is_clean FROM sessions WHERE id = ?", [session_id]
    ).fetchone()
    if row is not None:
        await conn.execute(
            "UPDATE public.sessions SET is_clean = $1 WHERE id = $2",
            [row[0], session_id],
        )


async def _backfill_user(
    conn: psycopg.AsyncConnection,
    duck: duckdb.DuckDBPyConnection,
    user_id: str,
) -> None:
    """Bulk-load all historical sessions for a user we haven't seen before."""
    logger.info("backfilling user %s", user_id)

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_SESSIONS_BY_USER, (user_id,))
        sessions = await cur.fetchall()

        await cur.execute(_ALL_PROBLEMS_BY_USER, (user_id,))
        problems_all = await cur.fetchall()

    by_session: dict[str, list] = defaultdict(list)
    for p in problems_all:
        by_session[str(p["session_id"])].append(p)

    for s in sessions:
        duck.execute("BEGIN")
        try:
            write_session(duck, s)
            write_problems(duck, by_session[str(s["id"])], s["duration_s"])
            duck.execute("COMMIT")
        except Exception:
            duck.execute("ROLLBACK")
            raise
        try:
            update_session_is_clean(duck, str(s["id"]), s["duration_s"])
        except duckdb.Error:
            logger.warning("is_clean update failed for session %s", s["id"])
        try:
            await _write_is_clean_to_pg(conn, duck, str(s["id"]))
        except Exception:
            logger.warning("is_clean pg write-back failed for session %s", s["id"])

    mark_backfilled(duck, user_id)
    logger.info(
        "backfill complete user=%s sessions=%d problems=%d",
        user_id, len(sessions), len(problems_all),
    )

    try:
        n = await upsert_weaknesses(duck, conn, user_id)
        logger.info("upserted %d weakness rows after backfill for user %s", n, user_id)
    except Exception:
        logger.exception("weakness upsert failed after backfill for user %s", user_id)

    try:
        await upsert_profile_stats(duck, conn, user_id)
    except Exception:
        logger.exception("profile_stats upsert failed after backfill for user %s", user_id)

    try:
        await upsert_number_grid_stats(duck, conn, user_id)
    except Exception:
        logger.exception("number_grid_stats upsert failed after backfill for user %s", user_id)

    try:
        await upsert_op_stats(duck, conn, user_id)
    except Exception:
        logger.exception("op_stats upsert failed after backfill for user %s", user_id)


async def _ingest_session(
    conn: psycopg.AsyncConnection,
    duck: duckdb.DuckDBPyConnection,
    session_id: str,
    user_id: str,
) -> None:
    # backfill history the first time we see this user
    if not is_backfilled(duck, user_id):
        await _backfill_user(conn, duck, user_id)
        # the session that triggered this notification is included in the backfill
        return

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_SESSION_BY_ID, (session_id,))
        session = await cur.fetchone()
        if not session:
            logger.warning("session %s not found — skipping", session_id)
            return

        await cur.execute(_PROBLEMS_BY_SESSION, (session_id,))
        problems = await cur.fetchall()

    # Defence: if Postgres says score > 0 but we got no problems, the session
    # row may have been notified before problem rows were committed in an unusual
    # client path.  Skip and let reconcile retry later.
    if len(problems) == 0 and session["score"] > 0:
        logger.warning(
            "session %s has score=%d but 0 problems — skipping (reconcile will retry)",
            session_id, session["score"],
        )
        return

    duck.execute("BEGIN")
    try:
        write_session(duck, session)
        write_problems(duck, problems, session["duration_s"])
        duck.execute("COMMIT")
    except Exception:
        duck.execute("ROLLBACK")
        raise

    try:
        update_session_is_clean(duck, session_id, session["duration_s"])
    except duckdb.Error:
        logger.warning("is_clean update failed for session %s", session_id)
    try:
        await _write_is_clean_to_pg(conn, duck, session_id)
    except Exception:
        logger.warning("is_clean pg write-back failed for session %s", session_id)

    logger.info(
        "ingested session=%s user=%s mode=%s score=%d problems=%d",
        session_id, user_id, session["mode"], session["score"], len(problems),
    )

    try:
        n = await upsert_weaknesses(duck, conn, user_id, session_id=session_id)
        logger.info("upserted %d weakness rows for user %s", n, user_id)
    except Exception:
        logger.exception("weakness upsert failed for session %s", session_id)

    try:
        await upsert_profile_stats(duck, conn, user_id)
    except Exception:
        logger.exception("profile_stats upsert failed for session %s", session_id)

    try:
        await upsert_number_grid_stats(duck, conn, user_id)
    except Exception:
        logger.exception("number_grid_stats upsert failed for session %s", session_id)

    try:
        await upsert_op_stats(duck, conn, user_id)
    except Exception:
        logger.exception("op_stats upsert failed for session %s", session_id)


async def _find_missing(
    conn: psycopg.AsyncConnection,
    duck: duckdb.DuckDBPyConnection,
    since_days: int = 14,
) -> list[tuple[str, str]]:
    """Return (session_id, user_id) pairs present in Postgres but not in DuckDB."""
    duck_ids = {r[0] for r in duck.execute("SELECT id FROM sessions").fetchall()}
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT id, user_id FROM public.sessions WHERE started_at > now() - interval '{since_days} days'"
        )
        pg_sessions = await cur.fetchall()
    return [(str(s["id"]), str(s["user_id"])) for s in pg_sessions if str(s["id"]) not in duck_ids]


async def _reconcile(
    pg_dsn: str,
    duck: duckdb.DuckDBPyConnection,
    since_days: int = 14,
) -> None:
    """Fetch sessions from Postgres missing in DuckDB and ingest them."""
    try:
        async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
            missing = await _find_missing(conn, duck, since_days)

        if not missing:
            return

        logger.info("reconcile: found %d missing sessions", len(missing))
        for sid, uid in missing:
            try:
                async with await psycopg.AsyncConnection.connect(pg_dsn) as conn:
                    await _ingest_session(conn, duck, sid, uid)
            except Exception:
                logger.exception("reconcile: failed to ingest session %s", sid)
    except Exception:
        logger.exception("reconcile failed")


async def _reconcile_loop(pg_dsn: str, duck: duckdb.DuckDBPyConnection) -> None:
    while True:
        await asyncio.sleep(_RECONCILE_INTERVAL_S)
        await _reconcile(pg_dsn, duck)


async def run(pg_dsn: str, duckdb_path: str) -> None:
    duck = duckdb.connect(duckdb_path)
    ensure_schema(duck)

    # Initial reconcile before entering the LISTEN loop
    await _reconcile(pg_dsn, duck)

    # Periodic reconcile runs in the background
    asyncio.create_task(_reconcile_loop(pg_dsn, duck))

    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                pg_dsn, autocommit=True
            ) as listen_conn:
                await listen_conn.execute(f"LISTEN {CHANNEL}")
                logger.info("connected — listening on '%s'", CHANNEL)

                async for notify in listen_conn.notifies():
                    try:
                        payload = json.loads(notify.payload)
                        session_id = payload["session_id"]
                        user_id = payload["user_id"]
                    except (json.JSONDecodeError, KeyError) as exc:
                        logger.error("bad notify payload %r: %s", notify.payload, exc)
                        continue

                    try:
                        async with await psycopg.AsyncConnection.connect(pg_dsn) as data_conn:
                            await _ingest_session(data_conn, duck, session_id, user_id)
                    except Exception:
                        logger.exception("failed to ingest session %s", session_id)

        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            logger.warning("pg connection lost (%s) — reconnecting in 5s", exc)
            # Re-reconcile after reconnect to catch anything missed during downtime
            await asyncio.sleep(5)
            await _reconcile(pg_dsn, duck)
