"""Tests for the latency_bands feature computation."""
from __future__ import annotations

import duckdb
import pytest

from mental_math.features import compute_latency_bands
from mental_math.ingest.store import ensure_schema, write_problems, write_session

USER = "cccccccc-0000-0000-0000-000000000001"
SESSION_ID = "dddddddd-0000-0000-0000-000000000001"

BASE_SESSION = {
    "id": SESSION_ID,
    "user_id": USER,
    "mode": "ranked",
    "ruleset": "default_v1",
    "score": 10,
    "duration_s": 120,
    "started_at": None,
    "seed": 1,
    "app_version": "0.1.0",
    "settings": {},
}


def _problem(pid, seq, op, a, b, answer, latency_ms):
    return {
        "id": pid,
        "session_id": SESSION_ID,
        "user_id": USER,
        "seq": seq,
        "op": op,
        "a": a,
        "b": b,
        "answer": answer,
        "shown_ms": 1000,
        "solved_ms": 1000 + latency_ms if latency_ms else None,
        "latency_ms": latency_ms,
        "keystrokes": [],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, BASE_SESSION)
    return db


def test_empty_returns_empty(duck):
    df = compute_latency_bands(duck, USER)
    assert df.empty
    for col in ("op", "band_a_min", "band_a_max", "band_b_min", "band_b_max",
                "avg_latency_ms", "p90_latency_ms", "sample_count", "mis_entry_rate"):
        assert col in df.columns


def test_unsolved_excluded(duck):
    # problem with no latency (unsolved)
    unsolved = _problem(1, 0, "add", 5, 5, 10, None)
    write_problems(duck, [unsolved], 120)
    df = compute_latency_bands(duck, USER)
    assert df.empty


def test_add_banding(duck):
    # 3 problems in add band a=2-11, b=2-11 (both operands in [5,5])
    problems = [_problem(i, i, "add", 5, 5, 10, 1000 + i * 100) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    add = df[df["op"] == "add"]
    assert len(add) == 1
    row = add.iloc[0]
    assert row["band_a_min"] == 2
    assert row["band_a_max"] == 11
    assert row["band_b_min"] == 2
    assert row["band_b_max"] == 11
    assert row["sample_count"] == 3
    # avg_latency_ms is now a geometric mean (equal weights when timestamps null)
    import numpy as np
    expected_geo = np.exp(np.mean(np.log([1000, 1100, 1200])))
    assert abs(row["avg_latency_ms"] - expected_geo) < 1


def test_min_samples_filter(duck):
    # only 2 problems — below MIN_SAMPLES=3
    problems = [_problem(i, i, "add", 5, 5, 10, 1000) for i in range(2)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    assert df.empty


def test_mul_narrow_band(duck):
    # mul: a=7 (a_width=1 → band [7,7]), b=50 (b_width=10 → band [42,51])
    problems = [_problem(i, i, "mul", 7, 50, 350, 2000) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    mul = df[df["op"] == "mul"]
    assert len(mul) == 1
    row = mul.iloc[0]
    assert row["band_a_min"] == 7
    assert row["band_a_max"] == 7
    assert row["band_b_min"] == 42
    assert row["band_b_max"] == 51


def test_sub_uses_b_and_answer(duck):
    # sub: a=20 (not banded), b=12 (subtracted), answer=8
    # band_a maps to b=12 → band 2-11? No: 12 clips to [12,21]
    problems = [_problem(i, i, "sub", 20, 12, 8, 1500) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    sub = df[df["op"] == "sub"]
    assert len(sub) == 1
    row = sub.iloc[0]
    # b=12 → band 12-21; answer=8 → band 2-11
    assert row["band_a_min"] == 12
    assert row["band_a_max"] == 21
    assert row["band_b_min"] == 2
    assert row["band_b_max"] == 11


def test_div_uses_b_and_answer(duck):
    # div: a=56 (not banded), b=7 (divisor), answer=8
    # band_a maps to b=7, a_width=1 → band [7,7]
    # band_b maps to answer=8 → band [2,11]
    problems = [_problem(i, i, "div", 56, 7, 8, 1800) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    div = df[df["op"] == "div"]
    assert len(div) == 1
    row = div.iloc[0]
    assert row["band_a_min"] == 7
    assert row["band_a_max"] == 7
    assert row["band_b_min"] == 2
    assert row["band_b_max"] == 11


def test_multiple_ops_returned(duck):
    problems = []
    for i in range(3):
        problems.append(_problem(10 + i, 10 + i, "add", 5,  5,  10,  1000))
        problems.append(_problem(20 + i, 20 + i, "mul", 7, 50, 350, 2000))
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    assert set(df["op"].unique()) == {"add", "mul"}


# ---------------------------------------------------------------------------
# User isolation
# ---------------------------------------------------------------------------

def test_user_isolation(duck):
    """Results for user A must not include user B's problems, and vice versa."""
    other_user = "ffffffff-0000-0000-0000-000000000001"
    other_session = {**BASE_SESSION, "id": "eeeeeeee-0000-0000-0000-000000000001", "user_id": other_user}
    write_session(duck, other_session)

    # USER: 3 add problems
    user_problems = [_problem(100 + i, 100 + i, "add", 5, 5, 10, 1000) for i in range(3)]
    write_problems(duck, user_problems, 120)

    # other_user: 3 mul problems (different op so we can verify isolation bidirectionally)
    other_problems = [
        {**_problem(900 + i, i, "mul", 7, 8, 56, 2000),
         "session_id": other_session["id"],
         "user_id": other_user}
        for i in range(3)
    ]
    write_problems(duck, other_problems, 120)

    df_user  = compute_latency_bands(duck, USER)
    df_other = compute_latency_bands(duck, other_user)

    # USER sees only add, not other_user's mul
    assert set(df_user["op"].unique()) == {"add"}
    # other_user sees only mul, not USER's add
    assert set(df_other["op"].unique()) == {"mul"}


# ---------------------------------------------------------------------------
# Multiple bands within one op
# ---------------------------------------------------------------------------

def test_add_cross_band_separation(duck):
    """Problems in two distinct bands → two rows, not one merged row."""
    problems = []
    for i in range(3):
        problems.append(_problem(30 + i, 30 + i, "add",  5,  5,  10, 1000))  # band [2,11] x [2,11]
        problems.append(_problem(40 + i, 40 + i, "add", 15, 15,  30, 2000))  # band [12,21] x [12,21]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    add = df[df["op"] == "add"]
    assert len(add) == 2
    mins = set(add["band_a_min"].tolist())
    assert mins == {2, 12}


# ---------------------------------------------------------------------------
# Band boundary conditions
# ---------------------------------------------------------------------------

def test_add_operand_at_max(duck):
    """Operand exactly at the configured max should clip band_max correctly."""
    problems = [_problem(50 + i, 50 + i, "add", 100, 50, 150, 1500) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    add = df[df["op"] == "add"]
    assert len(add) == 1
    row = add.iloc[0]
    # a=100 → band_min=92, band_max=min(92+9, 100)=100
    assert row["band_a_min"] == 92
    assert row["band_a_max"] == 100


def test_mul_a_at_exact_max(duck):
    """mul a=12 (max) → 2-unit band is [12, 12] after clipping."""
    problems = [_problem(60 + i, 60 + i, "mul", 12, 7, 84, 1800) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    mul = df[df["op"] == "mul"]
    assert len(mul) == 1
    row = mul.iloc[0]
    assert row["band_a_min"] == 12
    assert row["band_a_max"] == 12


def test_mul_a_at_band_boundary(duck):
    """mul a=6, a_width=1 → band [6,6]."""
    problems = [_problem(70 + i, 70 + i, "mul", 6, 20, 120, 1200) for i in range(3)]
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    mul = df[df["op"] == "mul"]
    row = mul.iloc[0]
    assert row["band_a_min"] == 6
    assert row["band_a_max"] == 6


# ---------------------------------------------------------------------------
# Average latency correctness
# ---------------------------------------------------------------------------

def test_null_timestamps_produce_geometric_mean(duck):
    """With equal weights (null timestamps), avg is the geometric mean."""
    import numpy as np
    latencies = [800, 1200, 1600, 2000]
    for i, lat in enumerate(latencies):
        write_problems(duck, [_problem(80 + i, 80 + i, "add", 5, 5, 10, lat)], 120)

    df = compute_latency_bands(duck, USER)
    add = df[df["op"] == "add"]
    assert len(add) == 1
    expected_geo = np.exp(np.mean(np.log(latencies)))
    assert abs(add.iloc[0]["avg_latency_ms"] - expected_geo) < 1


# ---------------------------------------------------------------------------
# All four ops
# ---------------------------------------------------------------------------

def test_all_four_ops(duck):
    problems = []
    for i in range(3):
        problems.append(_problem(200 + i,  200 + i,  "add",  5,  5,  10,  1000))
        problems.append(_problem(210 + i,  210 + i,  "sub", 20, 12,   8,  1500))
        problems.append(_problem(220 + i,  220 + i,  "mul",  7, 50, 350,  2000))
        problems.append(_problem(230 + i,  230 + i,  "div", 56,  7,   8,  1800))
    write_problems(duck, problems, 120)

    df = compute_latency_bands(duck, USER)
    assert set(df["op"].unique()) == {"add", "sub", "mul", "div"}
