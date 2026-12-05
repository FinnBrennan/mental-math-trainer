-- sessions.is_clean: written back by the Python pipeline after each session.
-- NULL = not yet assessed; true = ranked, no blur, no stalls, active near end;
-- false = ranked but failed one of those checks, or not ranked.
-- Frontend uses this to distinguish clean runs from left-out runs on the chart.

alter table public.sessions add column if not exists is_clean boolean default null;

create index if not exists sessions_user_clean_idx
  on public.sessions (user_id, is_clean, started_at desc)
  where is_clean is not null;
