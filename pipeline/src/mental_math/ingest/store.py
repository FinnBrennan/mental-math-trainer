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
            session_pct     FLOAT,          -- shown_ms / (duration_s * 1000); fatigue proxy
            answer_digits   INTEGER,        -- digit count of answer; complexity proxy
            n_keystrokes    INTEGER,
            n_backspace     INTEGER,
            had_paste       BOOLEAN,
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

    # tracks which users have had all historical sessions bulk-loaded
    duck.execute("""
        CREATE TABLE IF NOT EXISTS backfilled_users (
            user_id       VARCHAR PRIMARY KEY,
            backfilled_at TIMESTAMPTZ DEFAULT now()
        )
    """)

    # sequences for surrogate keys
    duck.execute("CREATE SEQUENCE IF NOT EXISTS keystroke_id_seq START 1")

    # Latency band history — one row per (user, op, band, session) for improvement tracking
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

    # Thompson Sampling arm states — one row per (user, op, band)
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
    duck.execute(
        """
        INSERT INTO sessions
            (id, user_id, mode, ruleset, score, duration_s,
             started_at, seed, app_version, settings)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            json.dumps(session.get("settings")),
        ],
    )


def write_problems(
    duck: duckdb.DuckDBPyConnection,
    problems: list[dict[str, Any]],
    duration_s: int,
) -> None:
    for p in problems:
        ks_raw: list[dict] = p.get("keystrokes") or []
        if isinstance(ks_raw, str):
            ks_raw = json.loads(ks_raw)

        n_ks = len(ks_raw)
        n_bs = sum(1 for k in ks_raw if k.get("is_backspace"))
        had_paste = any(k.get("normalized_key") == "paste" for k in ks_raw)
        solved = p["solved_ms"] is not None
        session_pct = (
            min(1.0, round(p["shown_ms"] / (duration_s * 1000), 4))
            if duration_s > 0 else None
        )
        answer_digits = len(str(abs(p["answer"])))

        duck.execute(
            """
            INSERT INTO problems
                (id, session_id, user_id, seq, op, a, b, answer,
                 shown_ms, solved_ms, latency_ms, solved, session_pct,
                 answer_digits, n_keystrokes, n_backspace, had_paste)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            [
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
                had_paste,
            ],
        )

        _write_keystrokes(duck, p["id"], str(p["session_id"]), str(p["user_id"]), p["seq"], ks_raw)


def _write_keystrokes(
    duck: duckdb.DuckDBPyConnection,
    problem_id: int,
    session_id: str,
    user_id: str,
    problem_seq: int,
    keystrokes: list[dict],
) -> None:
    for k in keystrokes:
        duck.execute(
            """
            INSERT INTO keystrokes
                (id, problem_id, session_id, user_id, problem_seq,
                 keystroke_seq, event_type, normalized_key, is_backspace,
                 client_timestamp_ms, delta_from_prev_ms,
                 delta_from_question_start_ms)
            VALUES (nextval('keystroke_id_seq'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (problem_id, keystroke_seq) DO NOTHING
            """,
            [
                problem_id,
                session_id,
                user_id,
                problem_seq,
                k.get("keystroke_seq"),
                k.get("event_type"),
                k.get("normalized_key"),
                k.get("is_backspace"),
                k.get("client_timestamp_ms"),
                k.get("delta_from_prev_ms"),
                k.get("delta_from_question_start_ms"),
            ],
        )
