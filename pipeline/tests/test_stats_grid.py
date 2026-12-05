"""Tests for number_grid_stats computation."""
from __future__ import annotations

from datetime import UTC, datetime

import duckdb
import pytest

from mental_math.ingest.store import ensure_schema, write_problems, write_session
from mental_math.stats.grid import build_number_grid_stats

USER = "aaaaaaaa-9999-0000-0000-000000000001"
SID = "bbbbbbbb-9999-0000-0000-000000000001"

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


def _session(sid=SID, is_clean=True):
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


def _problem(pid, seq, op, a, b, answer, latency_ms=1500, sid=SID):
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
        "keystrokes": [],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, _session())
    db.execute("UPDATE sessions SET is_clean = true WHERE id = ?", [SID])
    return db


def _write_mul_problems(duck, multiplier, count=5):
    problems = [
        _problem(multiplier * 100 + i, multiplier * 100 + i, "mul", multiplier, 10, multiplier * 10, latency_ms=multiplier * 500)
        for i in range(count)
    ]
    write_problems(duck, problems, 120)


def _write_add_problems(duck, addend, count=5, carry=False):
    base_a = 15 if carry else 3
    problems = [
        _problem(addend * 100 + i, addend * 100 + i, "add", base_a, addend, base_a + addend, latency_ms=addend * 300)
        for i in range(count)
    ]
    write_problems(duck, problems, 120)
    if carry:
        # mark carry flag
        for p in problems:
            duck.execute("UPDATE problems SET carry = true WHERE id = ?", [p["id"]])


class TestBuildNumberGridStats:
    def test_empty_returns_empty_list(self, duck):
        result = build_number_grid_stats(duck, USER)
        assert result == []

    def test_mul_cell_created_with_enough_data(self, duck):
        _write_mul_problems(duck, multiplier=3, count=5)
        result = build_number_grid_stats(duck, USER)
        mul_cells = [r for r in result if r["op"] == "mul"]
        assert len(mul_cells) == 1
        assert mul_cells[0]["number"] == 3
        assert mul_cells[0]["avg_latency_ms"] == pytest.approx(1500.0, rel=0.05)
        assert mul_cells[0]["sample_count"] == 5

    def test_mul_cell_not_created_below_min_samples(self, duck):
        _write_mul_problems(duck, multiplier=4, count=2)
        result = build_number_grid_stats(duck, USER)
        assert not any(r["op"] == "mul" and r["number"] == 4 for r in result)

    def test_add_cell_created_with_enough_data(self, duck):
        _write_add_problems(duck, addend=5, count=5)
        result = build_number_grid_stats(duck, USER)
        add_cells = [r for r in result if r["op"] == "add"]
        assert len(add_cells) == 1
        assert add_cells[0]["number"] == 5

    def test_add_cell_has_carry_breakdown(self, duck):
        _write_add_problems(duck, addend=7, count=5, carry=True)
        result = build_number_grid_stats(duck, USER)
        add_cells = [r for r in result if r["op"] == "add" and r["number"] == 7]
        assert len(add_cells) == 1
        assert "carry_avg_ms" in add_cells[0]

    def test_multiple_ops_returned(self, duck):
        _write_mul_problems(duck, multiplier=6, count=5)
        _write_add_problems(duck, addend=8, count=5)
        result = build_number_grid_stats(duck, USER)
        ops = {r["op"] for r in result}
        assert "mul" in ops
        assert "add" in ops

    def test_number_range_2_to_12(self, duck):
        for m in [2, 7, 12]:
            _write_mul_problems(duck, multiplier=m, count=5)
        result = build_number_grid_stats(duck, USER)
        mul_numbers = {r["number"] for r in result if r["op"] == "mul"}
        assert mul_numbers == {2, 7, 12}

    def test_latency_outside_range_excluded(self, duck):
        problems = [
            _problem(9000 + i, 9000 + i, "mul", 5, 10, 50, latency_ms=200)  # too fast
            for i in range(5)
        ]
        write_problems(duck, problems, 120)
        result = build_number_grid_stats(duck, USER)
        mul_cells = [r for r in result if r["op"] == "mul" and r["number"] == 5]
        assert len(mul_cells) == 0  # all latencies below 300ms, excluded

    def test_non_clean_session_problems_excluded(self, duck):
        SID2 = "cccccccc-9999-0000-0000-000000000001"
        dirty_session = {**_session(SID2), "id": SID2}
        write_session(duck, dirty_session)
        duck.execute("UPDATE sessions SET is_clean = false WHERE id = ?", [SID2])
        problems = [
            _problem(8000 + i, 8000 + i, "mul", 9, 10, 90, latency_ms=1000, sid=SID2)
            for i in range(5)
        ]
        write_problems(duck, problems, 120)
        result = build_number_grid_stats(duck, USER)
        # Only data from clean session (SID) should count - no multiplier 9 from clean session
        mul_9 = [r for r in result if r["op"] == "mul" and r["number"] == 9]
        assert len(mul_9) == 0

    def test_result_contains_required_keys(self, duck):
        _write_mul_problems(duck, multiplier=11, count=5)
        result = build_number_grid_stats(duck, USER)
        cell = next(r for r in result if r["op"] == "mul" and r["number"] == 11)
        assert "op" in cell
        assert "number" in cell
        assert "avg_latency_ms" in cell
        assert "sample_count" in cell
