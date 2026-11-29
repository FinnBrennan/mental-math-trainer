-- improvement_pct: percentage latency reduction vs the user's first recorded
-- baseline for that band.  Positive = got faster.  NULL = first observation.
alter table public.user_weaknesses
  add column if not exists improvement_pct real;

comment on column public.user_weaknesses.improvement_pct is
  'Percentage latency improvement vs first-ever baseline for this band. '
  'Positive means faster. NULL when no prior baseline exists.';
