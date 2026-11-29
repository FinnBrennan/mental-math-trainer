# Mental Math Trainer

https://finns-zetamac.vercel.app

A Zetamac-style mental arithmetic trainer. You play timed rounds of addition, subtraction, multiplication and division — same number ranges as Zetamac so scores are comparable. The interesting part is what happens after you play.

## The idea

Most arithmetic trainers tell you your score. This one tries to tell you *why* your score is what it is. After each game, a pipeline analyses your full problem history to find which number bands are actually costing you time, recommends drills to fix the worst ones, and then tracks whether you got faster.

## How it works

When you finish a game, the session gets saved to Postgres. A Python service running on Fly.io picks up a NOTIFY event and processes your history through DuckDB:

- **MAD outlier filtering** — drops responses where `|latency − median| > 3×MAD` per band. One tab-switch shouldn't permanently inflate a band's average.
- **EWMA weighting** — recent problems count more. 30-day half-life exponential decay so a practice session from six months ago doesn't dilute today's data.
- **Bayesian weakness scoring** — z-score across bands with shrinkage `n/(n+5)`. Bands with only two observations can't rank above well-evidenced ones just because those two happened to be slow.
- **Thompson Sampling** — a Beta distribution arm per (op, band). Alpha increments when you're still struggling in a band, beta when you've improved. Sample θ ~ Beta(α,β) and pick the top four. This balances drilling known weaknesses against surfacing bands you haven't touched in a while.
- **Improvement tracking** — snapshots band averages each run. The next run computes `(prev − current) / prev × 100` so the drill card can show something like `2.3s → 1.8s ↓22%` after you practice.

The reason for DuckDB rather than doing all of this in Postgres: Postgres is the system of record. DuckDB is a columnar analytics engine that runs in-process — it's the right tool for the feature computation step and keeps that logic cleanly separated from the production database.

## Stack

- **Frontend** — Next.js 15, TypeScript, Tailwind, Supabase Auth
- **Database** — Supabase Postgres with row-level security
- **Pipeline** — Python 3.12, DuckDB, pandas, NumPy, psycopg3
- **Infra** — Vercel for the web app, Fly.io for the pipeline with a persistent encrypted volume for DuckDB
- **CI** — GitHub Actions, lints and tests on every PR, auto-deploys the pipeline to Fly.io on merge to main

## Tests

```bash
cd pipeline
uv run pytest        # 127 tests
uv run ruff check .
```
