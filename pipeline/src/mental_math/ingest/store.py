"""DuckDB schema and write helpers for the ingest layer."""
from __future__ import annotations

import json
import logging
from typing import Any

import duckdb

logger = logging.getLogger(__name__)


def ensure_schema(duck: duckdb.DuckDBPyConnection) -> None:
    duck.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id           VARCHAR PRIMARY KEY,
            user_id      VARCHAR  NOT NULL,
            mode         VARCHAR  NOT NULL,
            ruleset      VARCHAR,
            score        INTEGER  NOT NULL,
            duration_s   INTEGER  NOT NULL,
            started_at   TIMESTAMPTZ,
            seed         BIGINT,
            app_version  VARCHAR,
            settings     JSON,
            client_meta  JSON,
            is_clean     BOOLEAN,
            ingested_at  TIMESTAMPTZ DEFAULT now()
        )
    """)

    duck.execute("""
        CREATE TABLE IF NOT EXISTS problems (
            id              BIGINT  PRIMARY KEY,
            session_id      VARCHAR NOT NULL,
            user_id         VARCHAR NOT NULL,
            seq             INTEGER NOT NULL,
            op              VARCHAR NOT NULL,
            a               INTEGER NOT NULL,
            b               INTEGER NOT NULL,
            answer          INTEGER NOT NULL,
            shown_ms        INTEGER NOT NULL,
            solved_ms       INTEGER,
            -- derived at ingest time
            latency_ms      INTEGER,
            solved          BOOLEAN NOT NULL,
            session_pct     FLOAT,
            answer_digits   INTEGER,
            n_keystrokes    INTEGER,
            n_backspace     INTEGER,
            n_blur          INTEGER,
            had_paste       BOOLEAN,
            think_ms        INTEGER,
            type_ms         INTEGER,
            mis_entry       BOOLEAN,
            carry           BOOLEAN,
            UNIQUE (session_id, seq)
        )
    """)

    duck.execute("""
        CREATE TABLE IF NOT EXISTS keystrokes (
            id                          BIGINT PRIMARY KEY,
            problem_id                  BIGINT  NOT NULL,
            session_id                  VARCHAR NOT NULL,
            user_id                     VARCHAR NOT NULL,
            problem_seq                 INTEGER NOT NULL,
            keystroke_seq               INTEGER NOT NULL,
            event_type                  VARCHAR,
            normalized_key              VARCHAR,
            is_backspace                BOOLEAN,
            client_timestamp_ms         BIGINT,
            delta_from_prev_ms          INTEGER,
            delta_from_question_start_ms INTEGER,
            UNIQUE (problem_id, keystroke_seq)
        )
    """)

    duck.execute("""
        CREATE TABLE IF NOT EXISTS backfilled_users (
            user_id       VARCHAR PRIMARY KEY,
            backfilled_at TIMESTAMPTZ DEFAULT now()
        )
    """)

    duck.execute("CREATE SEQUENCE IF NOT EXISTS keystroke_id_seq START 1")

    duck.execute("""
        CREATE TABLE IF NOT EXISTS band_history (
            user_id        VARCHAR     NOT NULL,
            op             VARCHAR     NOT NULL,
            band_a_min     INTEGER     NOT NULL,
            band_b_min     INTEGER     NOT NULL,
            avg_latency_ms REAL        NOT NULL,
            sample_count   INTEGER     NOT NULL,
            computed_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    duck.execute("""
        CREATE TABLE IF NOT EXISTS ts_arms (
            user_id    VARCHAR NOT NULL,
            op         VARCHAR NOT NULL,
            band_a_min INTEGER NOT NULL,
            band_b_min INTEGER NOT NULL,
            alpha      REAL    NOT NULL DEFAULT 1.0,
            beta       REAL    NOT NULL DEFAULT 1.0,
            n_trials   INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (user_id, op, band_a_min, band_b_min)
        )
    """)

    # Migrate existing schemas that lack the new columns
    _migrate_schema(duck)


def _migrate_schema(duck: duckdb.DuckDBPyConnection) -> None:
    """Add columns introduced in schema v0.2 to existing DuckDB files."""
    new_session_cols = [
        ("client_meta", "JSON"),
        ("is_clean", "BOOLEAN"),
    ]
    new_problem_cols = [
        ("n_blur",    "INTEGER"),
        ("think_ms",  "INTEGER"),
        ("type_ms",   "INTEGER"),
        ("mis_entry", "BOOLEAN"),
        ("carry",     "BOOLEAN"),
    ]
    existing_session = {
        r[0] for r in duck.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'sessions'").fetchall()
    }
    existing_problem = {
        r[0] for r in duck.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'problems'").fetchall()
    }
    for col, dtype in new_session_cols:
        if col not in existing_session:
            duck.execute(f"ALTER TABLE sessions ADD COLUMN {col} {dtype}")
    for col, dtype in new_problem_cols:
        if col not in existing_problem:
            duck.execute(f"ALTER TABLE problems ADD COLUMN {col} {dtype}")


def is_backfilled(duck: duckdb.DuckDBPyConnection, user_id: str) -> bool:
    row = duck.execute(
        "SELECT 1 FROM backfilled_users WHERE user_id = ?", [user_id]
    ).fetchone()
    return row is not None


def mark_backfilled(duck: duckdb.DuckDBPyConnection, user_id: str) -> None:
    duck.execute(
        "INSERT OR IGNORE INTO backfilled_users (user_id) VALUES (?)", [user_id]
    )


def write_session(
    duck: duckdb.DuckDBPyConnection,
    session: dict[str, Any],
) -> None:
    settings = session.get("settings")
    client_meta = session.get("client_meta")
    duck.execute(
        """
        INSERT INTO sessions
            (id, user_id, mode, ruleset, score, duration_s,
             started_at, seed, app_version, settings, client_meta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO NOTHING
        """,
        [
            str(session["id"]),
            str(session["user_id"]),
            session["mode"],
            session.get("ruleset"),
            session["score"],
            session["duration_s"],
            session.get("started_at"),
            session.get("seed"),
            session.get("app_version"),
            json.dumps(settings) if settings is not None else None,
            json.dumps(client_meta) if client_meta is not None else None,
        ],
    )


def _compute_carry(op: str, a: int, b: int, answer: int) -> bool | None:
    if op == "add":
        return bool((a % 10 + b % 10) >= 10)
    if op == "sub":
        return bool((a % 10) < (b % 10))
    return None


def write_problems(
    duck: duckdb.DuckDBPyConnection,
    problems: list[dict[str, Any]],
    duration_s: int,
) -> None:
    rows = []
    all_keystrokes: list[tuple] = []

    for p in problems:
        ks_raw: list[dict] = p.get("keystrokes") or []
        if isinstance(ks_raw, str):
            ks_raw = json.loads(ks_raw)

        keydowns = [k for k in ks_raw if k.get("event_type") in ("keydown", None, "") and k.get("event_type") != "blur"]
        # count only keydown events (or events with no type, for older data)
        n_ks = sum(1 for k in ks_raw if k.get("event_type") == "keydown" or k.get("event_type") is None)
        n_bs = sum(1 for k in ks_raw if k.get("is_backspace"))
        n_blur = sum(1 for k in ks_raw if k.get("event_type") == "blur")
        had_paste = any(k.get("normalized_key") == "paste" for k in ks_raw)
        solved = p["solved_ms"] is not None
        session_pct = (
            min(1.0, round(p["shown_ms"] / (duration_s * 1000), 4))
            if duration_s > 0 else None
        )
        answer_digits = len(str(abs(p["answer"])))

        # think_ms: delta_from_question_start_ms of first keydown
        kd_events = [k for k in ks_raw if k.get("event_type") == "keydown"]
        think_ms: int | None = None
        type_ms: int | None = None
        if kd_events:
            first_delta = kd_events[0].get("delta_from_question_start_ms")
            last_delta  = kd_events[-1].get("delta_from_question_start_ms")
            if first_delta is not None:
                think_ms = int(first_delta)
            if first_delta is not None and last_delta is not None and len(kd_events) > 1:
                type_ms = int(last_delta - first_delta)

        # mis_entry: more keydown strokes than answer digits (backspaces not logged)
        mis_entry = (n_ks > answer_digits) if n_ks > 0 else None

        carry = _compute_carry(p["op"], p["a"], p["b"], p["answer"])

        rows.append((
            p["id"],
            str(p["session_id"]),
            str(p["user_id"]),
            p["seq"],
            p["op"],
            p["a"],
            p["b"],
            p["answer"],
            p["shown_ms"],
            p["solved_ms"],
            p.get("latency_ms"),
            solved,
            session_pct,
            answer_digits,
            n_ks,
            n_bs,
            n_blur,
            had_paste,
            think_ms,
            type_ms,
            mis_entry,
            carry,
        ))

        for k in ks_raw:
            all_keystrokes.append((
                p["id"],
                str(p["session_id"]),
                str(p["user_id"]),
                p["seq"],
                k.get("keystroke_seq"),
                k.get("event_type"),
                k.get("normalized_key"),
                k.get("is_backspace"),
                k.get("client_timestamp_ms"),
                k.get("delta_from_prev_ms"),
                k.get("delta_from_question_start_ms"),
            ))

    if rows:
        duck.executemany(
            """
            INSERT INTO problems
                (id, session_id, user_id, seq, op, a, b, answer,
                 shown_ms, solved_ms, latency_ms, solved, session_pct,
                 answer_digits, n_keystrokes, n_backspace, n_blur, had_paste,
                 think_ms, type_ms, mis_entry, carry)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            rows,
        )

    if all_keystrokes:
        duck.executemany(
            """
            INSERT INTO keystrokes
                (id, problem_id, session_id, user_id, problem_seq,
                 keystroke_seq, event_type, normalized_key, is_backspace,
                 client_timestamp_ms, delta_from_prev_ms,
                 delta_from_question_start_ms)
            VALUES (nextval('keystroke_id_seq'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (problem_id, keystroke_seq) DO NOTHING
            """,
            all_keystrokes,
        )


def update_session_is_clean(
    duck: duckdb.DuckDBPyConnection,
    session_id: str,
    duration_s: int,
) -> None:
    """Compute and store is_clean flag after problems are written."""
    # Ranked/standard run, player was still active near end, no long stalls, no blur events
    duck.execute(
        """
        UPDATE sessions
        SET is_clean = (
            mode = 'ranked'
            AND (
                SELECT
                    MAX(COALESCE(solved_ms, 0)) >= 95000
                    AND MAX(COALESCE(latency_ms, 0)) <= 30000
                    AND SUM(COALESCE(n_blur, 0)) = 0
                FROM problems
                WHERE session_id = ?
            )
        )
        WHERE id = ?
        """,
        [session_id, session_id],
    )
