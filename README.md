# Mental Math Trainer

A competitive mental arithmetic game with an adaptive practice engine. Identifies your weakest number bands using statistical modelling and uses Thompson Sampling to recommend targeted drills — then tracks whether you actually improve.

**Live:** [mental-math-trainer.vercel.app](https://mental-math-trainer.vercel.app)

---

## Architecture

```
Browser (Next.js)
      │  plays ranked game
      ▼
Supabase Postgres ──NOTIFY──► Fly.io Python Pipeline
      │                               │
      │                          DuckDB (analytics layer)
      │                               │
      │                   ┌───────────┴───────────────┐
      │                   │     Feature Engineering    │
      │                   │  · MAD outlier filtering   │
      │                   │  · EWMA recency weighting  │
      │                   │  · p90 tail latency        │
      │                   └───────────┬───────────────┘
      │                               │
      │                   ┌───────────┴───────────────┐
      │                   │      Weakness Model        │
      │                   │  · Bayesian z-score        │
      │                   │  · Confidence shrinkage    │
      │                   └───────────┬───────────────┘
      │                               │
      │                   ┌───────────┴───────────────┐
      │                   │    Thompson Sampling       │
      │                   │  · Beta(α, β) per band     │
      │                   │  · Exploration vs exploit  │
      │                   └───────────┬───────────────┘
      │                               │
      └──── user_weaknesses ◄─────────┘
                │
                ▼
         Profile page shows
         top-4 targeted drills
         with before→after latency
```

## Stack

| Layer | Tech |
|---|---|
| Frontend | Next.js 15, TypeScript, Tailwind, Supabase Auth |
| Database | Supabase Postgres (sessions, problems, weaknesses) |
| Pipeline | Python 3.12, DuckDB, pandas, NumPy, psycopg3 |
| Deployment | Vercel (web) + Fly.io (pipeline, persistent volume) |
| CI/CD | GitHub Actions — test + lint on PR, auto-deploy on merge |

## How the pipeline works

Every completed game triggers a Postgres `NOTIFY`. The always-on Fly.io service receives it, loads the user's full problem history into DuckDB, then runs:

1. **MAD outlier filtering** — drops distracted responses where `|latency − median| > 3 × MAD` per band, ensuring the signal isn't skewed by tab-switches or pauses
2. **EWMA recency weighting** — exponential decay with 30-day half-life so recent practice counts more than old data
3. **p90 tail latency** — captures worst-case performance alongside the weighted mean
4. **Bayesian weakness scoring** — z-score with confidence shrinkage `n / (n + 5)` to avoid ranking low-sample bands on noise
5. **Thompson Sampling** — Beta distribution arms per band; samples θ ~ Beta(α, β) to balance exploring unfamiliar bands against exploiting known weaknesses
6. **Improvement tracking** — snapshots band averages each run; compares current vs previous session to surface `2.3s → 1.8s ↓22%` on drill cards

Results are written back to `user_weaknesses` in Postgres. DuckDB acts as a dedicated analytics layer — Postgres stays clean and append-only as the system of record.

## Running tests

```bash
cd pipeline
uv run pytest          # 127 tests
uv run ruff check .    # lint
```
