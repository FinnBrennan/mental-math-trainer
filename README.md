# Mental Math Trainer

https://finns-zetamac.vercel.app

I started doing Zetamac as a warmup before leetcode and interview prep. Realised I was genuinely bad at it, more specifically bad at certain number ranges, but I had no idea which ones or why. Rather than just grinding out as many reps as possible, I decided to build something that would actually diagnose the problem and tell me what to practice. The project ended up being a great way to get hands-on with data pipeline design, event-driven architecture, and use statistic topics from my courses in an actual algorithm.

The client and game engine were mostly AI-generated with me orchestrating the agents and design. The pipeline architecture, data model, and algorithm design were written completely by me. Allowing me to focus on the code and theory that was most important and relevant to me.

## What it does

You play timed arithmetic rounds with the same number ranges as Zetamac, so scores are directly comparable. After each game, a pipeline analyses your full problem history and surfaces which specific number bands are costing you the most time. Those bands and operators become targeted practice drills. The next time you play, it shows whether you got faster.

Supports multiple profiles. Sign in with GitHub or Google and your data is isolated from everyone else's via row-level security.

**Note:** I only just finished building out the project. I'm planning to use it seriously over the next month and come back to this README with before/after numbers and analysis. Hopefully I'll be able to quantify real improvement in my scores as a result of my algorithm.

## How the pipeline works

When a game finishes, the session gets written to Postgres and fires a NOTIFY event. A Python service on Fly.io is listening on that channel and picks it up immediately. It then loads your full problem history into DuckDB and runs it through the following:

**Outlier filtering** using median absolute deviation (MAD). Any response where `|latency - median| > 3 * MAD` for that band gets dropped. One tab-switch shouldn't permanently inflate your average for a problem.

**Recency weighting** with exponential decay. 30-day half-life, so a session from six months ago contributes much less than what you did today, allowing the targeted drills to be as relevant as possible.

**Weakness scoring** using z-scores with Bayesian shrinkage `n/(n+5)`. Without this, a band with two slow observations would rank above one with fifty. The shrinkage pulls sparse estimates toward the mean until there's enough data to trust them.

**Drill selection** via Thompson Sampling. Each (operation, number band) pair gets a Beta(alpha, beta) arm. Alpha goes up when you're still struggling in a band, beta when you've improved. Sampling from these distributions and picking the top four naturally balances targeting known weaknesses against revisiting bands you haven't touched in a while.

**Improvement tracking** by snapshotting band averages after each run. The drill card computes `(previous - current) / previous * 100` and shows something like `2.3s to 1.8s, down 22%` after you practice a band.

The pipeline processes your entire problem history each run, not just the latest session. First time it sees a user it backfills everything from Postgres. After that it ingests incrementally. DuckDB handles the computation in well under a second; end-to-end from finishing a game to seeing updated drills on your profile is a few seconds, mostly from network latency.

The reason for DuckDB rather than doing all of this in Postgres: Postgres is the core storage layer, not the analytics engine. DuckDB runs in-process and is very fast at the kind of windowed aggregations and feature computation this pipeline needs. It also keeps the analytics logic completely separate from production data, which matters if you ever want to change how the algorithm works without touching the main database.

## Stack

| Layer | Tech |
|---|---|
| Frontend | Next.js 15, TypeScript, Tailwind, Supabase Auth |
| Database | Supabase Postgres with row-level security |
| Pipeline | Python 3.12, DuckDB, pandas, NumPy, psycopg3 |
| Infra | Vercel (web), Fly.io (pipeline) with persistent encrypted volume |
| CI | GitHub Actions, lint and tests on every PR, auto-deploys pipeline on merge to main |

## Tests

```bash
cd pipeline
uv run pytest        # 127 tests
uv run ruff check .
```
