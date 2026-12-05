-- Extended analytics tables for Profile v2.
--
-- profile_stats gains form/floor/warmup/fatigue/mis-entry/keystrokes columns.
-- number_grid_stats: per-number latency for the weak spots heatmap (JSONB array per user).
-- op_stats: per-op aggregates for "where the time goes", "improving", and "mis-entries" panels.
-- All tables written by the Python pipeline; authenticated users read their own row(s) only.

-- ---- extend profile_stats ------------------------------------------------

alter table public.profile_stats
  add column if not exists form_score        float    default null,  -- median last 5 clean
  add column if not exists floor_score       float    default null,  -- worst last 10 clean
  add column if not exists prev_floor_score  float    default null,  -- worst of runs 2-11 (for "was X")
  add column if not exists warmup_score_1_3  float    default null,  -- avg score runs 1-3 of day
  add column if not exists warmup_score_4_6  float    default null,  -- avg score runs 4-6 of day
  add column if not exists warmup_score_7p   float    default null,  -- avg score runs 7+ of day
  add column if not exists fatigue_lat_q1_ms float    default null,  -- median latency 0-30s into game
  add column if not exists fatigue_lat_q2_ms float    default null,  -- 30-60s
  add column if not exists fatigue_lat_q3_ms float    default null,  -- 60-90s
  add column if not exists fatigue_lat_q4_ms float    default null,  -- 90s+
  add column if not exists mis_entry_pct     float    default null,  -- overall mis-entry rate
  add column if not exists total_keystrokes  int      default null,
  add column if not exists left_out_count    int      default null,  -- ranked but not clean
  add column if not exists best_session_id   text     default null,  -- for best-game panel
  add column if not exists points_on_table   float    default null;  -- pts/game potential at target speed

-- ---- number_grid_stats ---------------------------------------------------

create table if not exists public.number_grid_stats (
  user_id      uuid primary key references public.profiles(id) on delete cascade,
  grid         jsonb        not null default '[]'::jsonb,
  computed_at  timestamptz  not null default now()
);

alter table public.number_grid_stats enable row level security;

create policy "read own grid stats" on public.number_grid_stats
  for select to authenticated
  using (user_id = (select auth.uid()));

revoke all on public.number_grid_stats from anon, authenticated;
grant select on public.number_grid_stats to authenticated;

-- ---- op_stats ------------------------------------------------------------

create table if not exists public.op_stats (
  user_id         uuid  not null references public.profiles(id) on delete cascade,
  op              text  not null check (op in ('add', 'sub', 'mul', 'div')),
  think_p90_ms    float default null,
  type_p90_ms     float default null,
  carry_cost_ms   float default null,   -- add only
  borrow_cost_ms  float default null,   -- sub only
  mis_entry_pct   float default null,
  early_avg_ms    float default null,   -- avg latency in first 10 clean sessions
  current_avg_ms  float default null,   -- avg latency in last 10 clean sessions
  computed_at     timestamptz not null default now(),
  primary key (user_id, op)
);

alter table public.op_stats enable row level security;

create policy "read own op stats" on public.op_stats
  for select to authenticated
  using (user_id = (select auth.uid()));

revoke all on public.op_stats from anon, authenticated;
grant select on public.op_stats to authenticated;
