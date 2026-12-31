-- Run once in the Supabase SQL Editor for a new Tonie DANZA project.
-- An existing object with the same name stops the transaction.
begin;

-- Keep the writer disabled until the last step generates a password.
create role danza_writer nologin noinherit;
create schema danza;
revoke all on schema danza from public, anon, authenticated, service_role;

-- Keep mutable display metadata separate from the playback observations.
create table danza.tonieboxes (
    id text primary key check (btrim(id) <> ''),
    name text
);

create table danza.tonies (
    id text primary key check (btrim(id) <> ''),
    title text
);

-- A run spans token renewals. Each connection has a new session and clock.
create table danza.playback_events (
    id uuid primary key,
    observed_at timestamptz not null,
    run_id uuid not null,
    session_id uuid not null,
    elapsed_seconds double precision not null check (elapsed_seconds >= 0),
    toniebox_id text not null references danza.tonieboxes (id),
    tonie_id text references danza.tonies (id),
    event text not null check (event in ('playback', 'stopped', 'disconnected')),
    state text check (state in ('playing', 'paused', 'cleared', 'unknown')),
    chapter integer check (chapter >= 0),
    chapter_duration double precision check (chapter_duration > 0 and chapter_duration <= 86400),
    chapter_until_ms double precision check (chapter_until_ms > 0 and chapter_until_ms < 1e14),
    retained boolean,
    check (
        (event = 'playback' and state is not null and retained is not null)
        or (event <> 'playback' and state is null and retained is null and tonie_id is null
            and chapter is null and chapter_duration is null and chapter_until_ms is null)
    )
);
create index playback_events_observed_at on danza.playback_events (observed_at);

-- Keep the schema outside the Data API and deny default client access.
revoke all on all tables in schema danza from public, anon, authenticated, service_role;
alter table danza.tonieboxes enable row level security;
alter table danza.tonies enable row level security;
alter table danza.playback_events enable row level security;

-- One atomic write. No monitor access to the tables or arbitrary SQL as owner.
create function danza.save_playback(
    p_id uuid, p_observed_at timestamptz, p_run uuid, p_session uuid,
    p_elapsed double precision, p_box text, p_name text, p_tonie text, p_title text,
    p_event text, p_state text, p_chapter integer, p_duration double precision,
    p_until double precision, p_retained boolean
) returns void
language plpgsql security definer set search_path = ''
as $$
begin
    insert into danza.tonieboxes as b (id, name) values (p_box, p_name)
    on conflict (id) do update set name = excluded.name
    where excluded.name is not null and b.name is distinct from excluded.name;

    if p_tonie is not null then
        insert into danza.tonies as t (id, title) values (p_tonie, p_title)
        on conflict (id) do update set title = excluded.title
        where excluded.title is not null and t.title is distinct from excluded.title;
    end if;

    insert into danza.playback_events (
        id, observed_at, run_id, session_id, elapsed_seconds, toniebox_id, tonie_id,
        event, state, chapter, chapter_duration, chapter_until_ms, retained
    ) values (
        p_id, p_observed_at, p_run, p_session, p_elapsed, p_box, p_tonie,
        p_event, p_state, p_chapter, p_duration, p_until, p_retained
    ) on conflict (id) do nothing;
end;
$$;

revoke all on function danza.save_playback from public, anon, authenticated, service_role;
grant usage on schema danza to danza_writer;
grant execute on function danza.save_playback to danza_writer;

-- Generate the credential inside the dashboard session. The secret never
-- appears in this script. This temporary helper runs as the SQL Editor user.
create function pg_temp.enable_danza_writer() returns text
language plpgsql security invoker set search_path = ''
as $$
declare
    new_password text := gen_random_uuid()::text || gen_random_uuid()::text;
begin
    execute format('alter role danza_writer login password %L', new_password);
    return new_password;
end;
$$;

commit;

-- Copy this private result directly to [supabase] in secrets/tonies.toml.
select pg_temp.enable_danza_writer() as writer_password;
