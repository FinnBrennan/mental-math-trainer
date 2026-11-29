"""Postgres LISTEN → DuckDB ingest pipeline."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict

import duckdb
import psycopg
from psycopg.rows import dict_row

from .store import (
    ensure_schema,
    is_backfilled,
    mark_backfilled,
    write_problems,
    write_session,
)
from ..recommend.upsert import upsert_weaknesses

logger = logging.getLogger(__name__)

CHANNEL = "new_session"

# In-memory guard: users whose backfill is currently in-flight.
# Prevents duplicate backfills when two notifications arrive for the same
# new user before the first backfill has committed.
_backfilling: set[str] = set()

_SESSION_COLS = """
    id, user_id, mode, ruleset, score, duration_s,
    started_at, seed, app_version, settings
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


async def _ingest_session(
    conn: psycopg.AsyncConnection,
    duck: duckdb.DuckDBPyConnection,
    session_id: str,
    user_id: str,
) -> None:
    # backfill history the first time we see this user
    if not is_backfilled(duck, user_id):
        if user_id in _backfilling:
            logger.info("backfill already in progress for user %s, skipping", user_id)
            return
        _backfilling.add(user_id)
        try:
            await _backfill_user(conn, duck, user_id)
        finally:
            _backfilling.discard(user_id)
        # the session that triggered this notification is included in the
        # backfill, so we're done
        return

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_SESSION_BY_ID, (session_id,))
        session = await cur.fetchone()
        if not session:
            logger.warning("session %s not found — skipping", session_id)
            return

        await cur.execute(_PROBLEMS_BY_SESSION, (session_id,))
        problems = await cur.fetchall()

    duck.execute("BEGIN")
    try:
        write_session(duck, session)
        write_problems(duck, problems, session["duration_s"])
        duck.execute("COMMIT")
    except Exception:
        duck.execute("ROLLBACK")
        raise

    logger.info(
        "ingested session=%s user=%s mode=%s score=%d problems=%d",
        session_id, user_id, session["mode"], session["score"], len(problems),
    )

    try:
        n = await upsert_weaknesses(duck, conn, user_id, session_id=session_id)
        logger.info("upserted %d weakness rows for user %s", n, user_id)
    except Exception:
        logger.exception("weakness upsert failed for session %s", session_id)


async def run(pg_dsn: str, duckdb_path: str) -> None:
    duck = duckdb.connect(duckdb_path)
    ensure_schema(duck)

    while True:
        try:
            # Dedicated LISTEN connection — autocommit required, never used for queries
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
                        # Separate connection for data queries — keeps LISTEN conn clean
                        async with await psycopg.AsyncConnection.connect(pg_dsn) as data_conn:
                            await _ingest_session(data_conn, duck, session_id, user_id)
                    except Exception:
                        logger.exception("failed to ingest session %s", session_id)

        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            logger.warning("pg connection lost (%s) — reconnecting in 5s", exc)
            await asyncio.sleep(5)
