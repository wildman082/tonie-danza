# Set up Supabase for Tonie DANZA

Skip this guide if you only want local recordings. Supabase stores selected playback events in a private PostgreSQL database. You can keep local files too.

Start with a working recorder on [Windows](../README.md#windows-setup) or a [Raspberry Pi](PI_SETUP.md). Set up the database once. If you're moving an existing recorder to a Pi, [reuse the existing writer](PI_SETUP.md#optional-supabase-writes).

A Supabase **project** contains the database. The setup script groups three tables in a private **schema** called `danza`.

| Table | What you'll find there |
| --- | --- |
| `tonieboxes` | Box IDs and display names |
| `tonies` | Observed Tonie IDs and available catalog titles |
| `playback_events` | Timestamped playback changes and selected reconnect events |

## 1. Open or create a project

1. Sign in to the [Supabase dashboard](https://supabase.com/dashboard). If you already have an empty project dedicated to Tonie DANZA, open it and go to step 2.
2. Choose the organization that will own the project. Review its [plan and usage limits](https://supabase.com/pricing) before creating resources.
3. Select **New project**. Name it `tonie-danza`, generate a strong database password and save it in your password manager as the **project administrator password**.
4. Choose a nearby region. Check the proposed cost, create the project and wait for it to finish provisioning.

The recorder uses a restricted PostgreSQL login. You can skip API keys, Auth users and manual table creation. Keep `danza` out of the [Data API's exposed schemas](https://supabase.com/docs/guides/api/securing-your-api).

## 2. Prepare the private settings file

Open the private settings file on the machine that will run the recorder.

- **Windows** — Edit [`secrets/tonies.toml`](../README.md#configure-your-account).
- **Pi** — Run `sudoedit /opt/tonie-danza/secrets/tonies.toml`.

Uncomment the `[supabase]` heading and all three lines below it. If the section is missing, add it once at the end of the file.

```toml
[supabase]
projectRef = ""
host = ""
password = ""
```

Leave the Tonies password at the top of the file unchanged. The `password` under `[supabase]` is for `danza_writer`. You'll generate it in step 3. Keep the project administrator password out of this file.

## 3. Create the tables and writer once

1. Confirm the project name in the dashboard. Open **SQL Editor** → **New query** and use the default `postgres` role.
2. Paste the entire [CreatePlaybackSchema.sql](../CreatePlaybackSchema.sql) file. Clear any text selection so the full script runs, then click **Run**.
3. Copy the single value under `writer_password` in the results. Paste it between the quotes for `password` under `[supabase]` and save the file.

**Keep the result private.** Never share the password in chat, screenshots, SQL or Git. If the result is missing or you lose the password, [troubleshoot the writer](#troubleshooting) instead of rerunning the setup script.

## 4. Test the database setup

Open a **new query** in the same project. Copy all of [TestPlaybackSchema.sql](../TestPlaybackSchema.sql) into it and click **Run**. This test checks permissions and tries to save one synthetic event twice. It verifies that only one event exists, then rolls back the test changes.

The expected result is `Playback writer test passed. Test changes rolled back.`

Empty tables are expected. This test runs inside Supabase. The first live recording will test the connection from your device.

## 5. Configure the database connection

Open **Connect** → **Session pooler** in the project dashboard. Confirm port **5432**. Expand **View parameters** if available. Copy the [connection details](https://supabase.com/docs/guides/database/connecting-to-postgres) into `[supabase]`.

| TOML setting | What to copy |
| --- | --- |
| `projectRef` | The 20 characters after `postgres.` in the displayed username. Leave out `postgres.` itself. |
| `host` | The hostname only, shaped like `aws-0-<region>.pooler.supabase.com`. Copy the actual host exactly, including its cluster number. Omit the port, protocol and slashes. |
| `password` | The `writer_password` result from step 3. |

Save the file. The recorder supplies the port, database and writer username. Leave the connection string out of the file.

Open **Database → Settings → SSL Configuration** and choose **Download certificate**. The recorder uses this certificate to [verify the server and hostname](https://supabase.com/docs/guides/platform/ssl-enforcement).

- **Windows** — Save it as `secrets/supabase-ca.crt` in the repository. Show file name extensions in Explorer to check for a doubled extension. Continue to step 6.
- **Pi** — [Install the certificate and enable database writes](PI_SETUP.md#install-the-certificate), then skip to [step 7](#7-see-the-results).

## 6. Record your first playback on Windows

Open PowerShell in the repository root. Check that both private files are in place.

```powershell
Test-Path -LiteralPath .\secrets\supabase-ca.crt
Test-Path -LiteralPath .\secrets\tonies.toml
```

Both checks should print `True`. Stop any other recorder first, including the Pi service if it's running. Start with the Tonie off the box.

**Optional preview.** This contacts Tonies only. Wait for `Subscription accepted.`, place a Tonie and look for `Would save playback to playback history.` Remove the Tonie and press **Ctrl+C** before continuing.

```powershell
.\.venv\Scripts\python.exe CheckToniebox.py --live --playback --watch --preview
```

**Record playback.** This command writes new events to Supabase and a local file. Omit `--record` to save only to Supabase. It never uploads old files.

```powershell
.\.venv\Scripts\python.exe CheckToniebox.py --live --playback --watch --record --supabase
```

1. Wait for `Supabase playback writes enabled` and `Subscription accepted.` They may appear in either order. The Supabase message confirms the connection and permission check.
2. Place a Tonie, let it play and change chapters. For a longer test, wait for `Renewing Tonies access and resubscribing.` and another subscription message.
3. Remove the Tonie. Wait for the playback change to appear, then press **Ctrl+C**. Look for `Supabase events confirmed this run` with a count above zero.

For continuous recording, run the command again and keep Windows awake. There is no automatic backfill during downtime.

## 7. See the results

In **SQL Editor**, open a new query and run this read-only check. It shows the most recent observations first in UTC. Results can include personal names and listening times. Keep them private.

```sql
select e.observed_at at time zone 'UTC' as observed_utc,
       b.name as box, t.title as tonie, e.event, e.state, e.chapter, e.retained
from danza.playback_events as e
join danza.tonieboxes as b on b.id = e.toniebox_id
left join danza.tonies as t on t.id = e.tonie_id
order by e.observed_at desc
limit 20;
```

Look for a recent `playback` row with state `playing` and `retained` set to `false`. Chapter zero is valid. A removal can produce a `cleared` row with no title. Several rows can describe the same song play.

You can also open **Table Editor**, switch the schema selector from `public` to `danza` and choose `playback_events`. The query above is easier to read because it looks up the names for you.

### Check storage

The recorder keeps history until you remove it. Check usage periodically in the dashboard or run this read-only query. The database total includes other objects in the project.

```sql
select count(*) as events,
       pg_size_pretty(pg_total_relation_size('danza.playback_events')) as events_with_indexes,
       pg_size_pretty(pg_database_size(current_database())) as total_database
from danza.playback_events;
```

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The role or schema already exists | Stop. Check the project and whether step 3 already ran. Avoid deleting tables or recreating the project. |
| No `writer_password` appeared | Check the final result and any error. The setup saves the tables before it enables the writer. If setup failed, keep the first error for troubleshooting. If you lost a working password, see [Reset the writer password](#reset-the-writer-password). |
| The SQL test reports an error | Resolve the error before starting the recorder. If the editor reports an aborted transaction, run `rollback;` in that session. Review the first error. Share only a redacted error message if you need help. |
| `Supabase writes disabled` | Check that the project is running, that you selected **Session pooler**, that all three settings belong to the same project and that the CA file has the right name. Keep TLS verification enabled. |
| Zero events or empty tables | On Windows, check for `--supabase` in the step 6 command. On the Pi, check `enabled = true` and `supabase = true` under `[playback]`. Put a Tonie on the box after subscription. An initial snapshot or idle connection alone saves nothing. |
| Local file has more rows than Supabase | Expected. The local file includes connection diagnostics and idle snapshots. See [what the writer keeps](../README.md#supabase-history). |

### Reset the writer password

Use this only if the writer already exists and you need a replacement password. **The old writer password will stop working for new connections.** Stop the recorder first.

1. Open a new SQL Editor query. From [CreatePlaybackSchema.sql](../CreatePlaybackSchema.sql), copy the block beginning with `create function pg_temp.enable_danza_writer()` through its closing `$$;`.
2. In the new query, change the first line to `create or replace function pg_temp.enable_danza_writer() returns text`. Below the block, paste the final `select pg_temp.enable_danza_writer() as writer_password;` line from the file.
3. Run these two statements together. Update only the password under `[supabase]` in the private TOML file and restart the recorder.
