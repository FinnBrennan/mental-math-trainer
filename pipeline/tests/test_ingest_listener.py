"""Tests for the LISTEN → DuckDB ingest logic.

Uses unittest.mock to fake the psycopg async connection so no live Postgres
is needed. Each test calls asyncio.run() to drive the async functions.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, call

import duckdb
import pytest
from psycopg.rows import dict_row

from mental_math.ingest.listener import _backfill_user, _ingest_session
from mental_math.ingest.store import ensure_schema, is_backfilled, mark_backfilled

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

USER = "aaaaaaaa-0000-0000-0000-000000000001"
SID1 = "bbbbbbbb-0000-0000-0000-000000000001"
SID2 = "bbbbbbbb-0000-0000-0000-000000000002"

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _session(sid):
    return {
        "id": sid,
        "user_id": USER,
        "mode": "ranked",
        "ruleset": "default_v1",
        "score": 10,
        "duration_s": 120,
        "started_at": _NOW,
        "seed": 1,
        "app_version": "0.1.0",
        "settings": {"duration_sec": 120},
    }


def _problem(pid, sid, seq, op="add", a=5, b=5, answer=10, latency_ms=1000):
    return {
        "id": pid,
        "session_id": sid,
        "user_id": USER,
        "seq": seq,
        "op": op,
        "a": a,
        "b": b,
        "answer": answer,
        "shown_ms": 1000,
        "solved_ms": 1000 + latency_ms,
        "latency_ms": latency_ms,
        "keystrokes": json.dumps([]),
    }


def _make_cursor_cm(side_effects: list):
    """
    Build a mock async cursor context manager.

    side_effects is a list of return values consumed in order by successive
    fetchall() / fetchone() calls:
    - a list → returned by fetchall()
    - a dict or None → returned by fetchone()
    """
    cur = AsyncMock()
    _se = list(side_effects)

    async def _fetchall():
        v = _se.pop(0)
        assert isinstance(v, list), f"Expected list for fetchall, got {type(v)}"
        return v

    async def _fetchone():
        v = _se.pop(0)
        return v

    cur.fetchall = _fetchall
    cur.fetchone = _fetchone

    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=cur)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _make_conn(side_effects: list):
    """Wrap _make_cursor_cm in a mock connection."""
    conn = MagicMock()
    conn.cursor = MagicMock(return_value=_make_cursor_cm(side_effects))
    return conn


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    return db


# ---------------------------------------------------------------------------
# _backfill_user
# ---------------------------------------------------------------------------

class TestBackfillUser:
    def test_writes_all_sessions(self, duck):
        sessions = [_session(SID1), _session(SID2)]
        problems = [
            _problem(1, SID1, 0),
            _problem(2, SID2, 0),
        ]
        conn = _make_conn([sessions, problems])
        asyncio.run(_backfill_user(conn, duck, USER))

        count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        assert count == 2

    def test_writes_all_problems(self, duck):
        sessions = [_session(SID1)]
        problems = [_problem(10, SID1, 0), _problem(11, SID1, 1)]
        conn = _make_conn([sessions, problems])
        asyncio.run(_backfill_user(conn, duck, USER))

        count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
        assert count == 2

    def test_marks_user_as_backfilled(self, duck):
        assert not is_backfilled(duck, USER)
        conn = _make_conn([[], []])  # no sessions/problems
        asyncio.run(_backfill_user(conn, duck, USER))
        assert is_backfilled(duck, USER)

    def test_idempotent_on_duplicate_problems(self, duck):
        sessions = [_session(SID1)]
        problems = [_problem(20, SID1, 0)]
        conn1 = _make_conn([sessions, problems])
        conn2 = _make_conn([sessions, problems])
        asyncio.run(_backfill_user(conn1, duck, USER))
        asyncio.run(_backfill_user(conn2, duck, USER))

        count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
        assert count == 1

    def test_empty_history_still_marks_user(self, duck):
        conn = _make_conn([[], []])
        asyncio.run(_backfill_user(conn, duck, USER))
        assert is_backfilled(duck, USER)

    def test_groups_problems_by_session(self, duck):
        sessions = [_session(SID1), _session(SID2)]
        problems = [
            _problem(30, SID1, 0),
            _problem(31, SID2, 0),
            _problem(32, SID2, 1),
        ]
        conn = _make_conn([sessions, problems])
        asyncio.run(_backfill_user(conn, duck, USER))

        s1_count = duck.execute(
            "SELECT count(*) FROM problems WHERE session_id = ?", [SID1]
        ).fetchone()[0]
        s2_count = duck.execute(
            "SELECT count(*) FROM problems WHERE session_id = ?", [SID2]
        ).fetchone()[0]
        assert s1_count == 1
        assert s2_count == 2


# ---------------------------------------------------------------------------
# _ingest_session — first visit (triggers backfill)
# ---------------------------------------------------------------------------

class TestIngestSessionFirstVisit:
    def test_backfill_called_on_new_user(self, duck):
        sessions = [_session(SID1)]
        problems = [_problem(40, SID1, 0)]
        conn = _make_conn([sessions, problems])

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        assert is_backfilled(duck, USER)
        count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        assert count == 1

    def test_no_duplicate_session_after_backfill(self, duck):
        """The backfill includes the triggering session — it must not be written twice."""
        sessions = [_session(SID1)]
        problems = [_problem(50, SID1, 0)]
        conn = _make_conn([sessions, problems])

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        assert count == 1


# ---------------------------------------------------------------------------
# _ingest_session — returning user (backfill already done)
# ---------------------------------------------------------------------------

class TestIngestSessionKnownUser:
    def test_writes_new_session(self, duck):
        mark_backfilled(duck, USER)

        session = _session(SID1)
        problems = [_problem(60, SID1, 0)]
        conn = _make_conn([session, problems])  # fetchone → session, fetchall → problems

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        count = duck.execute("SELECT count(*) FROM sessions WHERE id = ?", [SID1]).fetchone()[0]
        assert count == 1

    def test_writes_problems_for_session(self, duck):
        mark_backfilled(duck, USER)

        session = _session(SID1)
        problems = [_problem(70, SID1, 0), _problem(71, SID1, 1)]
        conn = _make_conn([session, problems])

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        count = duck.execute("SELECT count(*) FROM problems WHERE session_id = ?", [SID1]).fetchone()[0]
        assert count == 2

    def test_skips_when_session_not_found(self, duck):
        mark_backfilled(duck, USER)

        conn = _make_conn([None, []])  # fetchone → None (session missing)

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        assert count == 0

    def test_idempotent_on_replay(self, duck):
        mark_backfilled(duck, USER)

        session = _session(SID1)
        problems = [_problem(80, SID1, 0)]

        for _ in range(2):
            conn = _make_conn([session, problems])
            asyncio.run(_ingest_session(conn, duck, SID1, USER))

        s_count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        p_count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
        assert s_count == 1
        assert p_count == 1

    def test_multiple_sessions_accumulated(self, duck):
        mark_backfilled(duck, USER)

        for idx, sid in enumerate([SID1, SID2]):
            session = _session(sid)
            problems = [_problem(90 + idx, sid, 0)]
            conn = _make_conn([session, problems])
            asyncio.run(_ingest_session(conn, duck, sid, USER))

        count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
        assert count == 2

    def test_zero_problems_session_still_written(self, duck):
        mark_backfilled(duck, USER)

        session = _session(SID1)
        conn = _make_conn([session, []])

        asyncio.run(_ingest_session(conn, duck, SID1, USER))

        count = duck.execute("SELECT count(*) FROM sessions WHERE id = ?", [SID1]).fetchone()[0]
        assert count == 1
        p_count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
        assert p_count == 0
