"""Tests for the weakness upsert orchestrator."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import duckdb
import pytest

from mental_math.ingest.store import ensure_schema, write_problems, write_session
from mental_math.recommend.upsert import upsert_weaknesses

USER = "cccccccc-2222-0000-0000-000000000001"
SID  = "dddddddd-2222-0000-0000-000000000001"


def _session(sid=SID):
    return {
        "id": sid, "user_id": USER, "mode": "ranked", "ruleset": "default_v1",
        "score": 10, "duration_s": 120, "started_at": None,
        "seed": 1, "app_version": "0.1.0", "settings": {},
    }


def _problem(pid, seq, op="add", a=5, b=5, answer=10, latency_ms=1000):
    return {
        "id": pid, "session_id": SID, "user_id": USER, "seq": seq,
        "op": op, "a": a, "b": b, "answer": answer,
        "shown_ms": 1000,
        "solved_ms": 1000 + latency_ms,
        "latency_ms": latency_ms,
        "keystrokes": [],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    write_session(db, _session())
    return db


def _mock_pg():
    pg = AsyncMock()
    pg.execute = AsyncMock()
    return pg


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# No data → returns 0, no Postgres calls
# ---------------------------------------------------------------------------

def test_empty_bands_returns_zero(duck):
    pg = _mock_pg()
    n = _run(upsert_weaknesses(duck, pg, USER))
    assert n == 0
    pg.execute.assert_not_called()


# ---------------------------------------------------------------------------
# Data present → upserts correct number of rows
# ---------------------------------------------------------------------------

def _write_n_bands(duck, n_bands: int):
    """Write 3 problems per add band for n_bands distinct a-buckets."""
    problems = []
    pid = 0
    for band_idx in range(n_bands):
        a = 5 + band_idx * 10  # 5, 15, 25, 35 → different 10-unit buckets
        for seq in range(3):
            problems.append(_problem(pid, pid, op="add", a=a, b=5, answer=a + 5, latency_ms=1000 + band_idx * 200))
            pid += 1
    write_problems(duck, problems, 120)


def test_upsert_returns_row_count(duck):
    _write_n_bands(duck, 2)
    pg = _mock_pg()
    n = _run(upsert_weaknesses(duck, pg, USER))
    assert n == 2


def test_upsert_calls_pg_execute_per_row(duck):
    _write_n_bands(duck, 3)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER))
    # 1 DELETE + 3 UPSERTs
    assert pg.execute.call_count == 4


def test_upsert_max_four_rows(duck):
    _write_n_bands(duck, 6)  # 6 bands available, only top 4 written
    pg = _mock_pg()
    n = _run(upsert_weaknesses(duck, pg, USER))
    assert n == 4
    # 1 DELETE + 4 UPSERTs
    assert pg.execute.call_count == 5


def test_upsert_fewer_than_4_deletes_stale(duck):
    """When only 2 bands exist the DELETE should cap at rank > 2."""
    _write_n_bands(duck, 2)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER))

    # First call must be the DELETE
    first_call_args = pg.execute.call_args_list[0]
    sql, params = first_call_args[0]
    assert "DELETE" in sql.upper()
    assert params[1] == 2  # rank > 2


def test_upsert_pg_params_match_schema(duck):
    """Verify the upserted row has the right column count and types."""
    _write_n_bands(duck, 1)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER))

    # Find the INSERT call (not the DELETE)
    insert_calls = [c for c in pg.execute.call_args_list if "INSERT" in c[0][0].upper()]
    assert len(insert_calls) == 1

    params = insert_calls[0][0][1]
    # (user_id, rank, op, band_a_min, band_a_max, band_b_min, band_b_max,
    #  avg_latency_ms, sample_count, improvement_pct, baseline_avg_ms)
    assert len(params) == 11
    assert params[0] == USER          # user_id
    assert params[1] == 1             # rank (1-indexed)
    assert isinstance(params[2], str) # op
    assert isinstance(params[7], float)  # avg_latency_ms
    assert isinstance(params[8], int)    # sample_count
    assert params[9] is None             # improvement_pct — None on first observation
    assert params[10] is None            # baseline_avg_ms — None on first observation


# ---------------------------------------------------------------------------
# Session-id path: arms get updated
# ---------------------------------------------------------------------------

def test_upsert_with_session_id_creates_ts_arms(duck):
    _write_n_bands(duck, 2)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER, session_id=SID))

    count = duck.execute("SELECT count(*) FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
    assert count >= 1  # at least one arm updated/created


def test_upsert_without_session_id_no_ts_update(duck):
    _write_n_bands(duck, 2)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER))  # no session_id

    count = duck.execute("SELECT count(*) FROM ts_arms WHERE user_id = ?", [USER]).fetchone()[0]
    assert count == 0


# ---------------------------------------------------------------------------
# Improvement tracking
# ---------------------------------------------------------------------------

def test_improvement_none_on_first_upsert(duck):
    """First observation has no baseline → improvement_pct must be None."""
    _write_n_bands(duck, 1)
    pg = _mock_pg()
    _run(upsert_weaknesses(duck, pg, USER))

    insert_calls = [c for c in pg.execute.call_args_list if "INSERT" in c[0][0].upper()]
    params = insert_calls[0][0][1]
    assert params[9] is None   # improvement_pct
    assert params[10] is None  # baseline_avg_ms


def test_improvement_positive_after_getting_faster(duck):
    """Second upsert after the user gets faster should produce positive improvement_pct."""
    # First run: slow (2000ms avg)
    problems_slow = [
        _problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=2000)
        for i in range(3)
    ]
    write_problems(duck, problems_slow, 120)
    _run(upsert_weaknesses(duck, _mock_pg(), USER))

    # Simulate improvement: replace problems with faster ones
    duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
    problems_fast = [
        _problem(10 + i, i, op="add", a=5, b=5, answer=10, latency_ms=1000)
        for i in range(3)
    ]
    write_problems(duck, problems_fast, 120)

    pg2 = _mock_pg()
    _run(upsert_weaknesses(duck, pg2, USER))

    insert_calls = [c for c in pg2.execute.call_args_list if "INSERT" in c[0][0].upper()]
    params = insert_calls[0][0][1]
    assert params[9] is not None and params[9] > 0   # improvement_pct > 0 = faster
    assert params[10] is not None                     # baseline_avg_ms populated


def test_improvement_negative_after_regression(duck):
    """If latency increases vs baseline, improvement_pct should be negative."""
    problems_fast = [_problem(i, i, op="add", a=5, b=5, answer=10, latency_ms=1000) for i in range(3)]
    write_problems(duck, problems_fast, 120)
    _run(upsert_weaknesses(duck, _mock_pg(), USER))

    duck.execute("DELETE FROM problems WHERE session_id = ?", [SID])
    problems_slow = [_problem(10 + i, i, op="add", a=5, b=5, answer=10, latency_ms=2000) for i in range(3)]
    write_problems(duck, problems_slow, 120)

    pg2 = _mock_pg()
    _run(upsert_weaknesses(duck, pg2, USER))

    insert_calls = [c for c in pg2.execute.call_args_list if "INSERT" in c[0][0].upper()]
    params = insert_calls[0][0][1]
    assert params[9] is not None and params[9] < 0   # improvement_pct < 0 = slower
    assert params[10] is not None                     # baseline_avg_ms populated


def test_band_history_snapshot_grows_each_run(duck):
    """Each upsert call snapshots current band avgs into band_history."""
    _write_n_bands(duck, 1)
    _run(upsert_weaknesses(duck, _mock_pg(), USER))
    _run(upsert_weaknesses(duck, _mock_pg(), USER))

    count = duck.execute(
        "SELECT count(*) FROM band_history WHERE user_id = ?", [USER]
    ).fetchone()[0]
    assert count == 2
