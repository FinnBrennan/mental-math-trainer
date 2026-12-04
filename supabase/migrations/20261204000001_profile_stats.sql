-- profile_stats: per-user lifetime and recent performance aggregate.
-- Written by the Python pipeline after each session via upsert_profile_stats().
-- Profile page reads this directly instead of running expensive aggregates.

create table public.profile_stats (
  user_id           uuid    primary key references public.profiles(id) on delete cascade,
  sessions_played   int     not null default 0,
  best_score        int     not null default 0,
  avg_score         float   not null default 0,
  problems_played   int     not null default 0,
  avg_latency_ms    float   not null default 0,
  target_ms         float   not null default 0,
  problems_per_game float   not null default 0,
  sessions_last_7d  int     not null default 0,
  latency_7d_ago_ms float   default null,  -- null until ≥7 days of data
  computed_at       timestamptz not null default now()
);

-- RLS: users can only read their own stats.
-- Write access via service role only (Python pipeline).
alter table public.profile_stats enable row level security;

create policy "read own profile stats" on public.profile_stats
  for select to authenticated
  using (user_id = (select auth.uid()));

revoke all on public.profile_stats from anon, authenticated;
grant select on public.profile_stats to authenticated;
