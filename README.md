# Tonie DANZA

**Device Analytics, Notifications & Zero-touch Automation**

Tonie DANZA tracks playback on a Toniebox and previews low-battery alerts. It saves playback events locally, in Supabase, or both. It never records audio.

[Quick start](#quick-start) · [Compatibility](#compatibility) · [Windows setup](#windows-setup) · [Raspberry Pi setup](docs/PI_SETUP.md) · [Update a Pi](docs/PI_SETUP.md#update-an-existing-playback-service) · [Optional Supabase setup](docs/SUPABASE_SETUP.md)

Tonie DANZA is an independent, unofficial project. It is not affiliated with, sponsored by or endorsed by Tonies. It reads from Tonies using your account and never sends device commands. Changes to the Tonies login or event format may interrupt recording.

| Feature | What to expect |
| --- | --- |
| Playback | Chapter changes, pauses, removals and timing when available. A chapter may be a song or a story. |
| Battery | Local alert previews for two recipients. No WhatsApp messages are sent. |
| History | Daily files and optional PostgreSQL storage. No automatic backfill, rankings or deletion. |
| Titles | Supabase can store standard Tonie titles and Creative Tonie names. The recorder doesn't look up individual track titles. |

## Quick start

With Git installed, clone the repository on your Windows PC or Raspberry Pi.

```bash
git clone https://github.com/wildman082/tonie-danza.git
cd tonie-danza
```

Choose how you want to run the recorder:

- **Windows:** Follow the [Windows setup](#windows-setup) to create a virtual environment, run offline tests and check live playback.
- **Raspberry Pi:** Follow the [Pi setup guide](docs/PI_SETUP.md) to install a native Python service that starts at boot and runs independently of an SSH session.
- **Storage:** Start with [local playback recordings](#local-playback-recordings), or follow the [Supabase guide](docs/SUPABASE_SETUP.md) to save selected playback events to a private database. Supabase is optional.

Before going live, configure your credentials in the private TOML file as described in your platform's setup guide. Keep the example configuration blank.

## Compatibility

Streaming requires exactly one Toniebox on your account and the `tngSettings` feature. [Check your account](#check-your-first-playback) before recording.

| Hardware or platform | Reported testing and support |
| --- | --- |
| Toniebox | Live testing succeeded on one box reporting `tngSettings`; the exact model was not independently identified. Compatibility with Toniebox 1, Toniebox 2 and Toniebox Lite has not been separately established. |
| Windows x64 | Development and live playback, authentication and Supabase tests were performed on CPython 3.14. Use the pinned Windows requirements. |
| Raspberry Pi OS | Live playback recording and Supabase writes were confirmed under systemd on Raspberry Pi OS 11 (Bullseye), 32-bit (armhf). The Pi guide targets CPython 3.11–3.14 on armhf and arm64; not every combination has been tested. |
| Other Linux distributions, macOS | Not tested. Platform-specific package hashes and setup steps may differ. |

Other Toniebox models, firmware versions and account configurations may behave differently. A successful box discovery alone does not prove that playback or battery events are available.

## Windows setup

The [Windows packages](requirements.txt) target **CPython 3.14 on Windows x64**. Open PowerShell in the repository root. Keep the virtual environment active for the examples below.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --only-binary=:all: --require-hashes -r requirements.txt
python -m unittest
python CheckToniebox.py --help
```

Expect `OK` from the offline tests, followed by the command help. The tests use synthetic data and require both `websockets` for streaming and Psycopg 3 for Supabase. Box discovery uses only the standard library.

### Configure your account

Copy [tonies.example.toml](tonies.example.toml) once. These commands leave any existing configuration intact.

```powershell
New-Item -ItemType Directory -Path .\secrets -Force | Out-Null
if (-not (Test-Path -LiteralPath .\secrets\tonies.toml)) {
    Copy-Item -LiteralPath .\tonies.example.toml -Destination .\secrets\tonies.toml
}
```

In `secrets/tonies.toml`, enter your Tonies email as `username` and your Tonies password as `password`. Keep both above `[monitor]`. Leave the example file blank. Only `--live` reads the private file.

**Credentials and local recordings are plaintext.** Restrict access to the project directory. Git ignores `secrets/` and `data/`. Keep these files, database exports, device IDs, tokens and unredacted logs out of commits, screenshots and issue reports. Battery previews can include your box name and charge level.

### Check your first playback

Check how many boxes your account reports.

```powershell
python CheckToniebox.py --live
```

Look for `Boxes returned: 1` and `tngSettings present`. If both appear, start with the Tonie off the box and run a short playback check.

```powershell
python CheckToniebox.py --live --playback
```

Wait for `Subscription accepted.`, then place a Tonie on the box. Look for `Playing chapter` followed by a number. The check runs for 45 seconds by default and saves no history.

A **retained snapshot** is an earlier reading replayed when you connect. Silence alone doesn't tell you whether the box is offline.

## CheckToniebox.py

Run one watcher at a time to avoid duplicate observations. Stop with Ctrl+C.

| Command | Use it to |
| --- | --- |
| `python CheckToniebox.py --live --listen` | Inspect message structure without printing raw payloads. |
| `python CheckToniebox.py --live --battery` | Sample battery readings and preview alerts. |
| `python CheckToniebox.py --live --playback --watch --record` | Append local files until stopped. |
| `python CheckToniebox.py --live --playback --watch --preview` | See which events Supabase would save without connecting to it. |
| `python CheckToniebox.py --live --playback --watch --supabase` | Write selected events after [Supabase setup](docs/SUPABASE_SETUP.md). |
| `python CheckToniebox.py --live --watch` | Run the features and outputs selected in TOML, as the Pi service does. |

### Combined monitoring

For one connection with local recording and battery previews, edit the existing tables in your private file. Keep your login fields at the top.

```toml
[playback]
enabled = true
record = true
supabase = false

[battery]
enabled = true
low = 20
reset = 30
recipients = ["first", "second"]
```

Start both features with the same command the Pi service uses.

```powershell
python CheckToniebox.py --live --watch
```

### How settings and flags interact

| Command after `--live` | What runs | Where playback goes |
| --- | --- | --- |
| `--watch` | Features with `enabled = true` in TOML. Enable at least one. | `record` and `supabase` under `[playback]`. Both default to `false`. |
| `--watch` with `--playback` or `--battery` | The requested features, unless a TOML `enabled` setting overrides them. | Command-line flags only. |
| `--playback` or `--battery` without `--watch` | The requested features for a short check. | Command-line flags only. |

With `--playback`, you can combine `--record` with either `--preview` or `--supabase`. Turning off playback disables all three outputs. For diagnostics, use only `--live --listen`.

The optional `[monitor]` settings take whole seconds.

| Setting | Default | Range | Purpose |
| --- | ---: | --- | --- |
| `timeoutSeconds` | 10 | 1–60 | HTTP, connection and initial acknowledgment timeouts |
| `sampleSeconds` | 45 | 1–55 | Duration of a check without `--watch` |
| `catalogCooldownSeconds` | 60 | 1–3600 | Minimum time between catalog requests for missing titles |

### Battery previews

By default, a live reading of **20% or less** triggers a preview for each recipient. A reading of **30% or more** resets the alert. Set `low` and `reset` to whole percentages with `0 <= low < reset <= 100`. Use two distinct, nonempty aliases for `recipients`.

- Charging or full status blocks a preview. Unknown charging status allows one.
- Missing percentages and retained readings cannot trigger or reset an alert.
- An empty `data/battery-preview.active` file prevents repeats across restarts. If the recorder misses a recharge, it waits for a live reading at or above `reset` before allowing another preview.

### Local playback recordings

`--record` appends one JSON object per line to `data/playback/YYYY-MM-DD.jsonl`. Files rotate at UTC midnight. A session can span two files. They remain on the device until you remove them.

| Fields | Meaning |
| --- | --- |
| `timestamp`, `session`, `elapsedSeconds` | UTC receipt time, random connection ID and elapsed time from a monotonic clock. |
| `event` | `connected`, `subscribed`, `playback`, `stopped` or `disconnected`. Planned renewals end a session with `stopped`. |
| `tonieboxId`, `tonie` | Original box and Tonie identifiers when available. The file omits names, MAC addresses and raw messages. |
| `state`, `retained` | Inferred playback state (`playing`, `paused`, `cleared`, `unknown`) and whether the broker replayed a snapshot. |
| `chapter`, `chapterDuration`, `chapterUntilMs` | Chapter index, duration in seconds and projected end in Unix milliseconds. Missing values are null. |

A playback message can repeat, and a projected end time does not prove a chapter finished. Count only observed time within a session. Leave disconnects and missing end records as gaps.

### Supabase history

Follow the [Supabase guide](docs/SUPABASE_SETUP.md) to set up and test the restricted database writer. You can also keep local files. The recorder never uploads previous files.

The database stores live playback changes, including pauses, clears and unknown readings. It saves stops and disconnects only while a chapter is active. It skips battery, volume and connection setup events.

Only the first playback reading after a reconnect can confirm that a chapter continued. For a retained snapshot to count, the Tonie, chapter and projected end must match exactly. The remaining time must also be plausible.

The writer looks up missing Tonie titles in the catalog. If a lookup fails or has to wait, the event can still be saved. A later lookup updates the shared title. Creative Tonie names can contain personal information.

### Operation and recovery

The recorder signs in at `login.tonies.com`, queries `api.tonie.cloud` and subscribes to MQTT over `wss://ici.tonie.cloud/`. Only watch mode keeps a refresh token in memory. It renews ten seconds before token expiry and opens a new session.

- **Connection loss.** Watch mode retries temporary failures after 2, 4 and 8 seconds with a little random delay. HTTP 429 rate limits increase these waits to 60, 120 and 240 seconds. A `Retry-After` header can extend the wait to one hour. A planned renewal resets the retry count. Short checks make one attempt.
- **Service restart.** Temporary failures that exhaust retries exit with status 75. The [systemd service](tonie-danza.service) restarts after 60 seconds. Check the journal for rejected credentials, invalid configuration or certificate errors. Exit codes 1 and 2 require manual attention.
- **Local write failure.** Check disk space and permissions. Playback-only mode stops. Combined monitoring reports the error and continues without the file.
- **Database outage.** The background writer retries a lost connection once with the same event ID. After a transient failure it waits 60 seconds, doubling up to 15 minutes, and resumes on a live event outside the failed session. An invalid login requires correction and restart. Local recording and battery previews can continue in combined mode.
- **Writer backlog.** Up to 16 events can wait in memory. Overflow drops the incoming event and starts a fresh database session on the next accepted live reading. Check for gaps even if the service is active.

## Project files

| File | Purpose |
| --- | --- |
| [CheckToniebox.py](CheckToniebox.py) | Command line, configuration and worker lifecycle |
| [ToniesFunctions.py](ToniesFunctions.py) | Authentication, box queries, MQTT, local recording and battery previews |
| [SupabaseFunctions.py](SupabaseFunctions.py) | Restricted database connection and event writes |
| [CreatePlaybackSchema.sql](CreatePlaybackSchema.sql) | One-time database setup |
| [TestPlaybackSchema.sql](TestPlaybackSchema.sql) | Synthetic write and permissions test with rollback |

## Acknowledgments

Thanks to [Raphzer/tonies-api](https://github.com/Raphzer/tonies-api) for informing the Tonies authentication, API and MQTT protocol research (reviewed revision: [`da89e5d`](https://github.com/Raphzer/tonies-api/tree/da89e5d70f06ff49e49aec4df1302fae8ae3604c), [Apache License 2.0](https://github.com/Raphzer/tonies-api/blob/da89e5d70f06ff49e49aec4df1302fae8ae3604c/LICENSE)). Tonie DANZA does not require the upstream SDK as a runtime dependency.

## Security

See the [security policy](SECURITY.md) for private vulnerability reporting and guidance on redacting sensitive information.

## License

Tonie DANZA is available under the [MIT License](LICENSE).
