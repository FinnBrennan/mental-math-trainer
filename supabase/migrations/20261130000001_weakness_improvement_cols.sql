-- Add improvement tracking columns expected by the Python pipeline upsert.
alter table public.user_weaknesses
  add column if not exists improvement_pct  float   default null,
  add column if not exists baseline_avg_ms  float   default null;
