"""Tests for the ingest store layer (schema + write helpers)."""
from __future__ import annotations

import json
from datetime import UTC, datetime

import duckdb
import pytest

from mental_math.ingest.store import (
    ensure_schema,
    is_backfilled,
    mark_backfilled,
    write_problems,
    write_session,
)

SESSION = {
    "id": "aaaaaaaa-0000-0000-0000-000000000001",
    "user_id": "bbbbbbbb-0000-0000-0000-000000000001",
    "mode": "ranked",
    "ruleset": "default_v1",
    "score": 42,
    "duration_s": 120,
    "started_at": datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC),
    "seed": 123456,
    "app_version": "0.1.0",
    "settings": {"duration_sec": 120, "enabled_ops": {"add": True, "sub": True, "mul": True, "div": True}},
}

PROBLEMS = [
    {
        "id": 1,
        "session_id": SESSION["id"],
        "user_id": SESSION["user_id"],
        "seq": 0,
        "op": "add",
        "a": 7,
        "b": 8,
        "answer": 15,
        "shown_ms": 1000,
        "solved_ms": 2500,
        "latency_ms": 1500,
        "keystrokes": [
            {
                "keystroke_seq": 0,
                "event_type": "keydown",
                "normalized_key": "digit",
                "is_backspace": False,
                "client_timestamp_ms": 1001,
                "delta_from_prev_ms": 0,
                "delta_from_question_start_ms": 1,
            },
            {
                "keystroke_seq": 1,
                "event_type": "keydown",
                "normalized_key": "digit",
                "is_backspace": False,
                "client_timestamp_ms": 1300,
                "delta_from_prev_ms": 299,
                "delta_from_question_start_ms": 300,
            },
        ],
    },
    {
        "id": 2,
        "session_id": SESSION["id"],
        "user_id": SESSION["user_id"],
        "seq": 1,
        "op": "mul",
        "a": 7,
        "b": 8,
        "answer": 56,
        "shown_ms": 3000,
        "solved_ms": None,  # unanswered
        "latency_ms": None,
        "keystrokes": [
            {
                "keystroke_seq": 0,
                "event_type": "keydown",
                "normalized_key": "backspace",
                "is_backspace": True,
                "client_timestamp_ms": 3100,
                "delta_from_prev_ms": 100,
                "delta_from_question_start_ms": 100,
            },
        ],
    },
]


@pytest.fixture
def duck() -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    return db


def test_schema_creates_tables(duck):
    tables = {r[0] for r in duck.execute("SHOW TABLES").fetchall()}
    assert {"sessions", "problems", "keystrokes", "backfilled_users"} <= tables


def test_write_session(duck):
    write_session(duck, SESSION)
    row = duck.execute(
        "SELECT id, mode, score, duration_s FROM sessions WHERE id = ?",
        [SESSION["id"]],
    ).fetchone()
    assert row == (SESSION["id"], "ranked", 42, 120)


def test_write_session_idempotent(duck):
    write_session(duck, SESSION)
    write_session(duck, SESSION)
    count = duck.execute("SELECT count(*) FROM sessions").fetchone()[0]
    assert count == 1


def test_write_problems_derived_fields(duck):
    write_session(duck, SESSION)
    write_problems(duck, PROBLEMS, SESSION["duration_s"])

    rows = duck.execute(
        "SELECT id, solved, session_pct, answer_digits, n_keystrokes, n_backspace, had_paste "
        "FROM problems ORDER BY seq"
    ).fetchall()

    p0_id, p0_solved, p0_pct, p0_digits, p0_nks, p0_nbs, p0_paste = rows[0]
    assert p0_id == 1
    assert p0_solved is True
    assert abs(p0_pct - (1000 / (120 * 1000))) < 1e-4  # rounded to 4 dp in store
    assert p0_digits == 2  # answer=15 → 2 digits
    assert p0_nks == 2
    assert p0_nbs == 0
    assert p0_paste is False

    p1_id, p1_solved, *_, p1_nbs, _ = rows[1]
    assert p1_id == 2
    assert p1_solved is False
    assert p1_nbs == 1


def test_keystrokes_flattened(duck):
    write_session(duck, SESSION)
    write_problems(duck, PROBLEMS, SESSION["duration_s"])

    rows = duck.execute(
        "SELECT problem_id, keystroke_seq, normalized_key, is_backspace, delta_from_prev_ms "
        "FROM keystrokes ORDER BY problem_id, keystroke_seq"
    ).fetchall()

    # 2 keystrokes for problem 1, 1 for problem 2
    assert len(rows) == 3
    assert rows[0] == (1, 0, "digit", False, 0)
    assert rows[1] == (1, 1, "digit", False, 299)
    assert rows[2] == (2, 0, "backspace", True, 100)


def test_backfill_tracking(duck):
    uid = SESSION["user_id"]
    assert not is_backfilled(duck, uid)
    mark_backfilled(duck, uid)
    assert is_backfilled(duck, uid)


def test_backfill_idempotent(duck):
    uid = SESSION["user_id"]
    mark_backfilled(duck, uid)
    mark_backfilled(duck, uid)  # should not raise
    count = duck.execute("SELECT count(*) FROM backfilled_users").fetchone()[0]
    assert count == 1


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def test_write_problems_idempotent(duck):
    write_session(duck, SESSION)
    write_problems(duck, PROBLEMS, SESSION["duration_s"])
    write_problems(duck, PROBLEMS, SESSION["duration_s"])
    count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
    assert count == 2  # one per problem, no duplicates


def test_write_keystrokes_idempotent(duck):
    write_session(duck, SESSION)
    write_problems(duck, PROBLEMS, SESSION["duration_s"])
    write_problems(duck, PROBLEMS, SESSION["duration_s"])
    count = duck.execute("SELECT count(*) FROM keystrokes").fetchone()[0]
    assert count == 3  # 2 for problem 1, 1 for problem 2 — no duplicates


# ---------------------------------------------------------------------------
# session_pct edge cases
# ---------------------------------------------------------------------------

def test_session_pct_zero_duration(duck):
    session = {**SESSION, "id": "aaaaaaaa-0000-0000-0000-000000000099", "duration_s": 0}
    write_session(duck, session)
    p = {**PROBLEMS[0], "id": 999, "session_id": session["id"]}
    write_problems(duck, [p], 0)
    pct = duck.execute("SELECT session_pct FROM problems WHERE id = 999").fetchone()[0]
    assert pct is None


def test_session_pct_late_problem(duck):
    write_session(duck, SESSION)
    # shown_ms > 60_000 means well past the halfway point of a 120s game
    p = {**PROBLEMS[0], "id": 998, "shown_ms": 90_000}
    write_problems(duck, [p], SESSION["duration_s"])
    pct = duck.execute("SELECT session_pct FROM problems WHERE id = 998").fetchone()[0]
    assert abs(pct - round(90_000 / 120_000, 4)) < 1e-4


# ---------------------------------------------------------------------------
# answer_digits
# ---------------------------------------------------------------------------

def test_answer_single_digit(duck):
    write_session(duck, SESSION)
    p = {**PROBLEMS[0], "id": 100, "answer": 7}
    write_problems(duck, [p], SESSION["duration_s"])
    digits = duck.execute("SELECT answer_digits FROM problems WHERE id = 100").fetchone()[0]
    assert digits == 1


def test_answer_negative_uses_abs(duck):
    write_session(duck, SESSION)
    p = {**PROBLEMS[0], "id": 101, "answer": -15}
    write_problems(duck, [p], SESSION["duration_s"])
    digits = duck.execute("SELECT answer_digits FROM problems WHERE id = 101").fetchone()[0]
    assert digits == 2


def test_answer_three_digits(duck):
    write_session(duck, SESSION)
    p = {**PROBLEMS[0], "id": 102, "answer": 144}
    write_problems(duck, [p], SESSION["duration_s"])
    digits = duck.execute("SELECT answer_digits FROM problems WHERE id = 102").fetchone()[0]
    assert digits == 3


# ---------------------------------------------------------------------------
# keystroke-derived flags
# ---------------------------------------------------------------------------

def test_had_paste_detected(duck):
    write_session(duck, SESSION)
    p = {
        **PROBLEMS[0],
        "id": 200,
        "keystrokes": [
            {"keystroke_seq": 0, "event_type": "keydown", "normalized_key": "paste",
             "is_backspace": False, "client_timestamp_ms": 1000,
             "delta_from_prev_ms": 0, "delta_from_question_start_ms": 0},
        ],
    }
    write_problems(duck, [p], SESSION["duration_s"])
    paste = duck.execute("SELECT had_paste FROM problems WHERE id = 200").fetchone()[0]
    assert paste is True


def test_had_paste_false_when_absent(duck):
    write_session(duck, SESSION)
    write_problems(duck, [PROBLEMS[0]], SESSION["duration_s"])
    paste = duck.execute("SELECT had_paste FROM problems WHERE id = 1").fetchone()[0]
    assert paste is False


def test_keystrokes_as_json_string(duck):
    """keystrokes stored as a JSON string rather than a list should still parse."""
    write_session(duck, SESSION)
    p = {
        **PROBLEMS[0],
        "id": 201,
        "keystrokes": json.dumps(PROBLEMS[0]["keystrokes"]),
    }
    write_problems(duck, [p], SESSION["duration_s"])
    nks = duck.execute("SELECT n_keystrokes FROM problems WHERE id = 201").fetchone()[0]
    assert nks == 2


# ---------------------------------------------------------------------------
# null latency (unsolved problem)
# ---------------------------------------------------------------------------

def test_null_latency_preserved(duck):
    write_session(duck, SESSION)
    write_problems(duck, [PROBLEMS[1]], SESSION["duration_s"])
    row = duck.execute(
        "SELECT solved, latency_ms FROM problems WHERE id = 2"
    ).fetchone()
    assert row == (False, None)


# ---------------------------------------------------------------------------
# Multiple sessions for the same user
# ---------------------------------------------------------------------------

def test_multiple_sessions_same_user(duck):
    session2 = {
        **SESSION,
        "id": "aaaaaaaa-0000-0000-0000-000000000002",
        "score": 55,
    }
    write_session(duck, SESSION)
    write_session(duck, session2)
    count = duck.execute(
        "SELECT count(*) FROM sessions WHERE user_id = ?", [SESSION["user_id"]]
    ).fetchone()[0]
    assert count == 2


def test_problems_across_sessions(duck):
    session2 = {**SESSION, "id": "aaaaaaaa-0000-0000-0000-000000000003"}
    write_session(duck, SESSION)
    write_session(duck, session2)

    p_s2 = [{**PROBLEMS[0], "id": 300, "session_id": session2["id"]}]
    write_problems(duck, PROBLEMS, SESSION["duration_s"])
    write_problems(duck, p_s2, session2["duration_s"])

    count = duck.execute("SELECT count(*) FROM problems").fetchone()[0]
    assert count == 3  # 2 from session 1, 1 from session 2


# ---------------------------------------------------------------------------
# New derived columns (Phase 1.4)
# ---------------------------------------------------------------------------

def _prob_with_keystrokes(pid, seq, ks, op="add", a=7, b=8, answer=15):
    return {
        "id": pid,
        "session_id": SESSION["id"],
        "user_id": SESSION["user_id"],
        "seq": seq,
        "op": op, "a": a, "b": b, "answer": answer,
        "shown_ms": 1000, "solved_ms": 3000, "latency_ms": 2000,
        "keystrokes": ks,
    }


def test_n_keystrokes_counts_only_keydown(duck):
    """blur events must not count toward n_keystrokes."""
    write_session(duck, SESSION)
    p = _prob_with_keystrokes(400, 0, [
        {"keystroke_seq": 0, "event_type": "keydown", "normalized_key": "1",
         "is_backspace": False, "client_timestamp_ms": 1100, "delta_from_prev_ms": 100, "delta_from_question_start_ms": 100},
        {"keystroke_seq": 1, "event_type": "blur", "normalized_key": None,
         "is_backspace": False, "client_timestamp_ms": 1500, "delta_from_prev_ms": 400, "delta_from_question_start_ms": 500},
        {"keystroke_seq": 2, "event_type": "keydown", "normalized_key": "5",
         "is_backspace": False, "client_timestamp_ms": 1800, "delta_from_prev_ms": 300, "delta_from_question_start_ms": 800},
    ])
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT n_keystrokes, n_blur FROM problems WHERE id = 400").fetchone()
    assert row[0] == 2   # 2 keydowns
    assert row[1] == 1   # 1 blur


def test_think_ms_and_type_ms(duck):
    """think_ms = first keydown delta; type_ms = last - first keydown delta."""
    write_session(duck, SESSION)
    p = _prob_with_keystrokes(401, 0, [
        {"keystroke_seq": 0, "event_type": "keydown", "normalized_key": "1",
         "is_backspace": False, "client_timestamp_ms": 1500, "delta_from_prev_ms": 500, "delta_from_question_start_ms": 500},
        {"keystroke_seq": 1, "event_type": "keydown", "normalized_key": "5",
         "is_backspace": False, "client_timestamp_ms": 1800, "delta_from_prev_ms": 300, "delta_from_question_start_ms": 800},
    ])
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT think_ms, type_ms FROM problems WHERE id = 401").fetchone()
    assert row[0] == 500   # first keydown at 500ms
    assert row[1] == 300   # 800 - 500


def test_mis_entry_true_when_keys_exceed_digits(duck):
    """3 keydowns for a 2-digit answer → mis_entry = True."""
    write_session(duck, SESSION)
    ks = [
        {"keystroke_seq": i, "event_type": "keydown", "normalized_key": str(i),
         "is_backspace": False, "client_timestamp_ms": 1000 + i * 100,
         "delta_from_prev_ms": 100, "delta_from_question_start_ms": (i + 1) * 100}
        for i in range(3)  # 3 keydowns
    ]
    p = _prob_with_keystrokes(402, 0, ks, answer=15)  # 2 digits
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT mis_entry FROM problems WHERE id = 402").fetchone()
    assert row[0] is True


def test_carry_add(duck):
    """add: a%10 + b%10 >= 10 → carry = True."""
    write_session(duck, SESSION)
    # 7 + 8 = 15; 7%10 + 8%10 = 15 >= 10 → carry
    p = _prob_with_keystrokes(403, 0, [], op="add", a=7, b=8, answer=15)
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT carry FROM problems WHERE id = 403").fetchone()
    assert row[0] is True


def test_no_carry_add(duck):
    """add: a%10 + b%10 < 10 → carry = False."""
    write_session(duck, SESSION)
    # 2 + 3 = 5; no carry
    p = _prob_with_keystrokes(404, 0, [], op="add", a=2, b=3, answer=5)
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT carry FROM problems WHERE id = 404").fetchone()
    assert row[0] is False


def test_borrow_sub(duck):
    """sub: a%10 < b%10 → borrow (carry=True)."""
    write_session(duck, SESSION)
    # 13 - 7 = 6; 3 < 7 → borrow
    p = _prob_with_keystrokes(405, 0, [], op="sub", a=13, b=7, answer=6)
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT carry FROM problems WHERE id = 405").fetchone()
    assert row[0] is True


def test_carry_null_for_mul(duck):
    """mul has no carry concept → carry = NULL."""
    write_session(duck, SESSION)
    p = _prob_with_keystrokes(406, 0, [], op="mul", a=7, b=8, answer=56)
    write_problems(duck, [p], SESSION["duration_s"])
    row = duck.execute("SELECT carry FROM problems WHERE id = 406").fetchone()
    assert row[0] is None


def test_is_clean_ranked_session(duck):
    """Ranked session: player active near end (solved_ms≥95k), no stall >30s, no blur → clean."""
    from mental_math.ingest.store import update_session_is_clean
    write_session(duck, SESSION)
    # Problem shown at 94s, solved at 97s → latency=3s, solved_ms=97000
    ps = [
        {**PROBLEMS[0], "id": 500, "shown_ms": 94000, "solved_ms": 97000, "latency_ms": 3000},
    ]
    write_problems(duck, ps, 120)
    update_session_is_clean(duck, SESSION["id"], 120)
    is_clean = duck.execute("SELECT is_clean FROM sessions WHERE id = ?", [SESSION["id"]]).fetchone()[0]
    assert is_clean is True


def test_is_clean_false_with_long_stall(duck):
    """A single solve taking > 30s marks the session as not clean."""
    from mental_math.ingest.store import update_session_is_clean
    write_session(duck, SESSION)
    # Problem shown at 60s, solved at 95s → latency=35s > 30s threshold
    ps = [
        {**PROBLEMS[0], "id": 501, "shown_ms": 60000, "solved_ms": 95000, "latency_ms": 35000},
    ]
    write_problems(duck, ps, 120)
    update_session_is_clean(duck, SESSION["id"], 120)
    is_clean = duck.execute("SELECT is_clean FROM sessions WHERE id = ?", [SESSION["id"]]).fetchone()[0]
    assert is_clean is False
