# Mental Math Trainer

A competitive mental arithmetic speed trainer with an adaptive practice engine. Play ranked games, identify your slowest number bands, drill them, and track whether you actually got faster.

**Live → [mental-math-trainer.vercel.app](https://mental-math-trainer.vercel.app)**

---

## What it does

Standard arithmetic trainers tell you your final score. This one tells you *why* your score is what it is and *what to do about it*.

After each game, a data pipeline analyses your full problem history to find which number ranges are costing you the most time. It then recommends up to four targeted drills — and after you practice, shows you the before/after split.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                      Browser (Next.js)                       │
│           ranked game · profile · targeted drills            │
└──────────────────────────┬──────────────────────────────────┘
                           │  session + problems
                           ▼
┌─────────────────────────────────────────────────────────────┐
│                   Supabase Postgres                          │
│        sessions · problems · profiles · user_weaknesses      │
└──────────────────────────┬──────────────────────────────────┘
                           │  LISTEN/NOTIFY
                           ▼
┌─────────────────────────────────────────────────────────────┐
│              Python Pipeline  (Fly.io, always-on)            │
│                                                              │
│  Ingest ──► DuckDB                                           │
│               │                                              │
│               ├─ MAD outlier filter                          │
│               │    drop |latency − median| > 3×MAD           │
│               │                                              │
│               ├─ EWMA recency weighting                      │
│               │    30-day half-life; recent reps count more  │
│               │                                              │
│               ├─ p90 tail latency per band                   │
│               │                                              │
│               ├─ Bayesian weakness score                     │
│               │    z-score × n/(n+5) confidence shrinkage    │
│               │                                              │
│               └─ Thompson Sampling recommendation            │
│                    Beta(α,β) arm per band                    │
│                    α += struggling count                     │
│                    β += improvement count                    │
│                    sample θ, pick top-4                      │
│                                                              │
│  Write ──► user_weaknesses (Postgres)                        │
│            avg_latency_ms · baseline_avg_ms · improvement_pct│
└─────────────────────────────────────────────────────────────┘
```

**Why DuckDB?** Postgres is the system of record. DuckDB is the analytics layer — columnar, vectorised, runs the full feature computation in-process without touching the production database mid-flight. The two databases have different jobs.

---

## Stack

| | |
|---|---|
| Frontend | Next.js 15, TypeScript, Tailwind CSS |
| Auth & storage | Supabase (Postgres + Auth + RLS) |
| Pipeline | Python 3.12 · DuckDB · pandas · NumPy · psycopg3 |
| Deployment | Vercel (web) · Fly.io (pipeline, persistent encrypted volume) |
| CI/CD | GitHub Actions — lint + test on PR, auto-deploy to Fly.io on merge |

---

## Pipeline in detail

Every completed game triggers a Postgres `NOTIFY`. The Fly.io service picks it up immediately and runs:

1. **Ingest** — bulk-loads the user's full problem history from Postgres into DuckDB; subsequent calls are incremental
2. **MAD outlier filter** — removes distracted responses (`|latency − median| > 3 × MAD` per band) so a single tab-switch doesn't inflate a band's average permanently
3. **EWMA weighting** — exponential decay with a 30-day half-life; a rep from six months ago matters far less than one from yesterday
4. **p90 tail latency** — alongside the weighted mean, tracks the 90th-percentile response time per band to catch high-variance weak spots
5. **Bayesian weakness score** — computes a cross-band z-score then applies confidence shrinkage `n / (n + 5)`: bands with few observations can't rank above well-evidenced ones
6. **Thompson Sampling** — maintains a Beta distribution arm per (user, op, band); `α` increments when a user is still struggling in that band, `β` when they've improved; sampling `θ ~ Beta(α, β)` and picking the top four balances showing known weak bands against surfacing neglected ones
7. **Improvement tracking** — snapshots band averages to `band_history` after each run; the next run computes `(prev_avg − current_avg) / prev_avg × 100` and writes `baseline_avg_ms` + `improvement_pct` to Postgres so the UI can show `2.3s → 1.8s ↓22%`

---

## Tests

```bash
cd pipeline
uv run pytest        # 127 tests
uv run ruff check .
```
