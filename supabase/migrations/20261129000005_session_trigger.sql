-- session_trigger: fires pg_notify('new_session', ...) after every session INSERT.
-- The Python ingestion pipeline LISTENs on this channel to pick up new sessions
-- and feed them into DuckDB for the algorithm layer.

create function public.notify_new_session()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  perform pg_notify(
    'new_session',
    json_build_object('session_id', NEW.id, 'user_id', NEW.user_id)::text
  );
  return NEW;
end;
$$;

create trigger on_session_created
  after insert on public.sessions
  for each row execute function public.notify_new_session();

-- Trigger functions are called by the trigger mechanism, not directly.
-- Strip all direct-call permissions.
revoke all on function public.notify_new_session() from public, anon, authenticated;
