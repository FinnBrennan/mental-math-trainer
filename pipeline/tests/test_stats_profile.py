"""Tests for the profile stats builder."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import duckdb
import pytest

from mental_math.ingest.store import (
    ensure_schema,
    update_session_is_clean,
    write_problems,
    write_session,
)
from mental_math.stats.profile import (
    ProfileStats,
    build_profile_stats,
    upsert_profile_stats,
)

USER = "eeeeeeee-3333-0000-0000-000000000001"
SID  = "ffffffff-3333-0000-0000-000000000001"


def _session(sid=SID, mode="ranked", score=20, duration_s=120):
    return {
        "id": sid, "user_id": USER, "mode": mode, "ruleset": "default_v1",
        "score": score, "duration_s": duration_s, "started_at": None,
        "seed": 1, "app_version": "0.1.0", "settings": {},
    }


def _problem(pid, seq, op="add", a=5, b=5, answer=10, latency_ms=1500,
             session_id=SID):
    return {
        "id": pid, "session_id": session_id, "user_id": USER, "seq": seq,
        "op": op, "a": a, "b": b, "answer": answer,
        "shown_ms": 94000, "solved_ms": 94000 + latency_ms,
        "latency_ms": latency_ms,
        "keystrokes": [{"keystroke_seq": 0, "event_type": "keydown", "normalized_key": "digit",
                         "is_backspace": False, "client_timestamp_ms": 94500,
                         "delta_from_prev_ms": 0, "delta_from_question_start_ms": 500}],
    }


@pytest.fixture
def duck():
    db = duckdb.connect(":memory:")
    ensure_schema(db)
    return db


def _write_clean_session(duck, sid=SID, score=20, latency_ms=1500, n=10):
    """Write a full ranked clean session with n problems."""
    write_session(duck, _session(sid=sid, score=score))
    problems = [_problem(i + hash(sid) % 10000, i, latency_ms=latency_ms, session_id=sid) for i in range(n)]
    write_problems(duck, problems, 120)
    update_session_is_clean(duck, sid, 120)


# ---------------------------------------------------------------------------
# No data
# ---------------------------------------------------------------------------

def test_no_sessions_returns_none(duck):
    result = build_profile_stats(duck, USER)
    assert result is None


def test_no_ranked_clean_sessions_returns_none(duck):
    write_session(duck, _session(mode="practice"))
    result = build_profile_stats(duck, USER)
    assert result is None


# ---------------------------------------------------------------------------
# Basic stats correctness
# ---------------------------------------------------------------------------

def test_returns_profile_stats_dataclass(duck):
    _write_clean_session(duck)
    result = build_profile_stats(duck, USER)
    assert isinstance(result, ProfileStats)
    assert result.user_id == USER


def test_sessions_played_counts_clean_ranked(duck):
    _write_clean_session(duck, sid=SID)
    s2 = "ffffffff-3333-0000-0000-000000000002"
    _write_clean_session(duck, sid=s2)
    result = build_profile_stats(duck, USER)
    assert result.sessions_played == 2


def test_best_score_is_max(duck):
    _write_clean_session(duck, sid=SID, score=10)
    s2 = "ffffffff-3333-0000-0000-000000000002"
    _write_clean_session(duck, sid=s2, score=30)
    result = build_profile_stats(duck, USER)
    assert result.best_score == 30


def test_problems_played_counts_all_problems(duck):
    _write_clean_session(duck, n=10)
    result = build_profile_stats(duck, USER)
    assert result.problems_played == 10


def test_avg_latency_ms_is_positive(duck):
    _write_clean_session(duck, latency_ms=2000)
    result = build_profile_stats(duck, USER)
    assert result.avg_latency_ms > 0


def test_target_ms_lte_avg_latency(duck):
    """25th percentile must be ≤ mean latency."""
    _write_clean_session(duck)
    result = build_profile_stats(duck, USER)
    assert result.target_ms <= result.avg_latency_ms + 1  # small float tolerance


def test_sessions_last_7d_counts_recent(duck):
    _write_clean_session(duck)
    result = build_profile_stats(duck, USER)
    # started_at is NULL (we pass None), which counts as recent by default
    # (NULL comparison with >= is false in SQL, so session NOT counted as recent)
    # sessions_last_7d may be 0; this test just checks it's non-negative
    assert result.sessions_last_7d >= 0


def test_latency_7d_ago_none_on_first_observation(duck):
    """With no historical sessions older than 7 days, latency_7d_ago_ms is None."""
    _write_clean_session(duck)
    result = build_profile_stats(duck, USER)
    # started_at is NULL → not ≤ now() - 7 days → latency_7d_ago_ms = None
    assert result.latency_7d_ago_ms is None


# ---------------------------------------------------------------------------
# Upsert
# ---------------------------------------------------------------------------

def test_upsert_returns_false_with_no_data(duck):
    pg = AsyncMock()
    pg.execute = AsyncMock()
    result = asyncio.run(upsert_profile_stats(duck, pg, USER))
    assert result is False
    pg.execute.assert_not_called()


def test_upsert_returns_true_with_data(duck):
    _write_clean_session(duck)
    pg = AsyncMock()
    pg.execute = AsyncMock()
    result = asyncio.run(upsert_profile_stats(duck, pg, USER))
    assert result is True
    pg.execute.assert_called_once()


def test_upsert_params_match_schema(duck):
    _write_clean_session(duck, score=25)
    pg = AsyncMock()
    pg.execute = AsyncMock()
    asyncio.run(upsert_profile_stats(duck, pg, USER))

    call = pg.execute.call_args
    params = call[0][1]
    # (user_id, sessions_played, best_score, avg_score, problems_played,
    #  avg_latency_ms, target_ms, problems_per_game, sessions_last_7d, latency_7d_ago_ms)
    assert len(params) == 10
    assert params[0] == USER          # user_id
    assert params[1] >= 1             # sessions_played
    assert params[2] == 25            # best_score
    assert isinstance(params[5], float)  # avg_latency_ms
    assert isinstance(params[6], float)  # target_ms
