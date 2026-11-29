-- baseline_avg_ms: the previous session's avg latency for this band,
-- stored alongside avg_latency_ms so the UI can show "2.3s → 1.8s ↓22%".
alter table public.user_weaknesses
  add column if not exists baseline_avg_ms real;

comment on column public.user_weaknesses.baseline_avg_ms is
  'Previous snapshot avg latency for this band (ms). '
  'Pair with avg_latency_ms to show before/after improvement on the UI.';
