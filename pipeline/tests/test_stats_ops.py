"""Tests for op_stats computation."""
from __future__ import annotations

from datetime import UTC, datetime

import duckdb
import pytest

from mental_math.ingest.store import ensure_schema, write_problems, write_session
from mental_math.stats.ops import build_op_stats

USER = "aaaaaaaa-7777-0000-0000-000000000001"
SID = "bbbbbbbb-7777-0000-0000-000000000001"

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


def _session(sid=SID):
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
        "settings": {},
    }


def _problem(pid, seq, op="add", a=5, b=5, answer=10, latency_ms=1500, sid=SID, think_ms=800, type_ms=400):
    return {
        "id": pid,
        "session_id": sid,
        "user_id": USER,
        "seq": seq,
        "op": op,
        "a": a,
        "b": b,
        "answer": answer,
        "shown_ms": 1000 * seq,
        "solved_ms": 1000 * seq + latency_ms,
        "latency_ms": latency_ms,
        "keystrokes": [
            {
                "keystroke_seq": 0,
                "event_type": "keydown",
                "normalized_key": "digit",
                "is_backspace": False,
                "client_timestamp_ms": 1000 * seq + think_ms,
                "delta_from_prev_ms": 0,
                "delta_from_question_start_ms": think_ms,
            },
            {
                "keystroke_seq": 1,
                "event_type": "keydown",
                "normalized_key": "digit",
                "is_backspace": False,
                "client_timestamp_ms": 1000 * seq + think_ms + type_ms,
                "delta_from_prev_ms": type_ms,
                "delta_from_question_start_ms": think_ms + type_ms,
            },
        ],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, _session())
    db.execute("UPDATE sessions SET is_clean = true WHERE id = ?", [SID])
    return db


_ID_COUNTER = 10000


def _write_n_problems(duck, op, count, latency_ms=1500, **kwargs):
    global _ID_COUNTER
    problems = []
    for i in range(count):
        p = _problem(_ID_COUNTER, _ID_COUNTER % 10000, op=op, latency_ms=latency_ms, **kwargs)
        p["id"] = _ID_COUNTER
        p["seq"] = _ID_COUNTER % 10000
        problems.append(p)
        _ID_COUNTER += 1
    write_problems(duck, problems, 120)
    return problems


class TestBuildOpStats:
    def test_empty_returns_empty_list(self, duck):
        assert build_op_stats(duck, USER) == []

    def test_single_op_returns_one_row(self, duck):
        _write_n_problems(duck, "add", 10)
        result = build_op_stats(duck, USER)
        assert len(result) == 1
        assert result[0]["op"] == "add"

    def test_multiple_ops_returned(self, duck):
        base_ids = {"add": 1000, "mul": 2000, "sub": 3000}
        for op, a, b, ans in [("add", 5, 3, 8), ("mul", 3, 7, 21), ("sub", 9, 3, 6)]:
            base = base_ids[op]
            problems = [
                {
                    "id": base + i,
                    "session_id": SID,
                    "user_id": USER,
                    "seq": base + i,
                    "op": op,
                    "a": a,
                    "b": b,
                    "answer": ans,
                    "shown_ms": (base + i) * 1000,
                    "solved_ms": (base + i) * 1000 + 1500,
                    "latency_ms": 1500,
                    "keystrokes": [],
                }
                for i in range(10)
            ]
            write_problems(duck, problems, 120)
        result = build_op_stats(duck, USER)
        ops_in_result = {r["op"] for r in result}
        assert "add" in ops_in_result
        assert "mul" in ops_in_result
        assert "sub" in ops_in_result

    def test_result_has_required_keys(self, duck):
        _write_n_problems(duck, "add", 10)
        result = build_op_stats(duck, USER)
        row = result[0]
        for key in ("op", "think_p90_ms", "type_p90_ms", "mis_entry_pct",
                    "early_avg_ms", "current_avg_ms"):
            assert key in row

    def test_mis_entry_pct_computed(self, duck):
        problems = [_problem(5000 + i, i, "add") for i in range(10)]
        write_problems(duck, problems, 120)
        # mark half as mis_entry
        for p in problems[:5]:
            duck.execute("UPDATE problems SET mis_entry = true WHERE id = ?", [p["id"]])
        result = build_op_stats(duck, USER)
        add_row = next(r for r in result if r["op"] == "add")
        assert add_row["mis_entry_pct"] == pytest.approx(50.0, abs=5.0)

    def test_below_min_problems_excluded(self, duck):
        _write_n_problems(duck, "div", 3)  # below MIN_PROBLEMS=5
        result = build_op_stats(duck, USER)
        assert not any(r["op"] == "div" for r in result)

    def test_carry_cost_computed_for_add(self, duck):
        problems = []
        for i in range(10):
            p = _problem(7000 + i, i, "add", a=15, b=5, answer=20, latency_ms=2000)
            problems.append(p)
        write_problems(duck, problems, 120)
        # mark half as carry
        for p in problems[:5]:
            duck.execute("UPDATE problems SET carry = true WHERE id = ?", [p["id"]])
        for p in problems[5:]:
            duck.execute("UPDATE problems SET carry = false WHERE id = ?", [p["id"]])
        result = build_op_stats(duck, USER)
        add_row = next((r for r in result if r["op"] == "add"), None)
        assert add_row is not None
        assert add_row["carry_cost_ms"] is not None

    def test_early_vs_current_avg_computed(self, duck):
        problems = [_problem(6000 + i, i, "add", latency_ms=1500) for i in range(10)]
        write_problems(duck, problems, 120)
        result = build_op_stats(duck, USER)
        add_row = next(r for r in result if r["op"] == "add")
        assert add_row["early_avg_ms"] is not None
        assert add_row["current_avg_ms"] is not None

    def test_non_clean_problems_excluded(self, duck):
        SID2 = "cccccccc-7777-0000-0000-000000000001"
        write_session(duck, {**_session(), "id": SID2})
        duck.execute("UPDATE sessions SET is_clean = false WHERE id = ?", [SID2])
        problems = [
            {**_problem(9000 + i, i, "add", latency_ms=9999), "session_id": SID2}
            for i in range(10)
        ]
        write_problems(duck, problems, 120)
        result = build_op_stats(duck, USER)
        # Only data from clean session - dirty session problems excluded
        add_rows = [r for r in result if r["op"] == "add"]
        # No clean add problems, so add should not appear
        assert len(add_rows) == 0
