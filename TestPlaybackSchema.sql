-- Run the entire check in a new Supabase SQL Editor query as postgres.
-- Both calls use one synthetic event ID. No test rows should persist.
begin;

do $$
begin
    if has_schema_privilege('anon', 'danza', 'USAGE')
        or has_schema_privilege('authenticated', 'danza', 'USAGE')
        or has_table_privilege('danza_writer', 'danza.playback_events', 'SELECT, INSERT, UPDATE, DELETE')
        or has_schema_privilege('danza_writer', 'danza', 'CREATE') then
        raise exception 'Unexpected direct privileges on playback history';
    end if;

    -- PostgreSQL 16+ can grant the creator ADMIN without SET. Allow the
    -- SQL Editor to assume the writer role only within this test transaction.
    if current_setting('server_version_num')::integer >= 160000 then
        execute 'grant danza_writer to postgres with set true';
    else
        execute 'grant danza_writer to postgres';
    end if;
end;
$$;

set local role danza_writer;
do $$
declare
    test_id uuid := gen_random_uuid();
begin
    perform set_config('danza.test_id', test_id::text, true);
    for attempt in 1..2 loop
        perform danza.save_playback(
            test_id, now(), test_id, test_id, 1.5, test_id::text, 'Demo box',
            test_id::text, 'Demo title', 'playback', 'playing', 0, 60, 1800000000000, false
        );
    end loop;
end;
$$;
reset role;

do $$
begin
    if (select count(*) from danza.playback_events e
        join danza.tonieboxes b on b.id = e.toniebox_id
        join danza.tonies t on t.id = e.tonie_id
        where e.id = current_setting('danza.test_id')::uuid and e.chapter = 0
          and b.name = 'Demo box' and t.title = 'Demo title') <> 1 then
        raise exception 'Expected one event with both catalog labels';
    end if;
end;
$$;

rollback;
select 'Playback writer test passed. Test changes rolled back.' as result;
