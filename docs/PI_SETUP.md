# Run the playback recorder on a Raspberry Pi

Run one systemd service for local playback recording and low-battery previews. It starts at boot and keeps running when you disconnect. Supabase is optional. Alerts appear in the journal only.

- **First install** — Start with step 1. You'll need Raspberry Pi OS, SSH access and a login with `sudo`.
- **Already recording** — [Check which copy is running](#check-which-copy-is-running) before updating.
- **Day-to-day use** — [Check logs, stop or restart the service](#operation-and-recovery).

The service runs as `toniedanza` from `/opt/tonie-danza`. The staging directory in your home folder is only for transfers and offline tests.

## 1. Check the Pi

Run these commands on the Pi before installing anything.

```bash
grep '^PRETTY_NAME=' /etc/os-release
dpkg --print-architecture
python3 --version
for py in python3.14 python3.13 python3.12 python3.11; do
    if command -v "$py"; then "$py" --version; fi
done
apt-cache policy python3
systemctl --version | head -1
timedatectl status
```

The recorder needs **Python 3.11 or newer** for [tomllib](https://docs.python.org/3/library/tomllib.html) and the pinned `websockets==17.4`. The Pi package hashes cover standard CPython 3.11–3.14 on arm64 and armhf. Check that the clock is synchronized. Events and filenames use UTC.

Use a compatible Python under `/usr` or `/opt`. Leave the OS interpreter intact. The service cannot access home directories.

## 2. Stage the files

Choose one method. Both copy the blank configuration template. Your private settings stay on the Pi.

### From a checkout on the Pi

Run these commands from the repository root on the Pi.

```bash
install -d -m 0700 "$HOME/tonie-danza-stage"
install -m 0644 CheckToniebox.py ToniesFunctions.py SupabaseFunctions.py \
    requirements-pi.txt tonie-danza.service tonies.example.toml test_*.py "$HOME/tonie-danza-stage/"
```

### From Windows

Open PowerShell in the repository root. Replace `youruser@yourpi.local` with your Pi login and hostname or IP address. Verify the host key the first time you connect.

```powershell
$Pi = 'youruser@yourpi.local'
ssh $Pi 'install -d -m 700 tonie-danza-stage'
scp .\CheckToniebox.py .\ToniesFunctions.py .\SupabaseFunctions.py .\requirements-pi.txt .\tonie-danza.service .\tonies.example.toml "${Pi}:tonie-danza-stage/"
scp .\test_battery.py .\test_discover.py .\test_listener.py .\test_playback.py .\test_supabase.py "${Pi}:tonie-danza-stage/"
ssh $Pi
```

## 3. Install Python packages and test offline

Run these commands **on the Pi** for a new installation. Stop if any command fails. For an existing installation, follow the [update instructions](#update-an-existing-playback-service).

```bash
cd ~/tonie-danza-stage
sudo apt update
sudo apt install ca-certificates libpq5 python3-venv
sudo useradd --system --user-group --home-dir /opt/tonie-danza --no-create-home --shell /usr/sbin/nologin toniedanza
sudo install -d -m 0755 /opt/tonie-danza
sudo install -d -o toniedanza -g toniedanza -m 0700 /opt/tonie-danza/data
sudo install -d -o root -g toniedanza -m 0750 /opt/tonie-danza/secrets
if ! sudo test -e /opt/tonie-danza/secrets/tonies.toml; then
    sudo install -o root -g toniedanza -m 0640 tonies.example.toml /opt/tonie-danza/secrets/tonies.toml
fi
```

Create the [virtual environment](https://www.raspberrypi.com/documentation/computers/os.html#use-pip-with-virtual-environments) as your SSH user. If you installed Python separately, change `BASE` to its absolute path and make sure it supports `venv`. [Psycopg](https://www.psycopg.org/psycopg3/docs/basic/install.html) uses `libpq5` for the tests and optional Supabase writer. You don't need a PostgreSQL server.

```bash
umask 022
sudo install -d -o "$(id -un)" -g "$(id -gn)" -m 0755 /opt/tonie-danza/.venv
BASE=/usr/bin/python3
"$BASE" -c 'import sys, tomllib; print(sys.version)' && "$BASE" -m venv /opt/tonie-danza/.venv
PY=/opt/tonie-danza/.venv/bin/python
"$PY" --version
PIP_CONFIG_FILE=/dev/null "$PY" -m pip install --index-url https://pypi.org/simple --only-binary=:all: --require-hashes -r requirements-pi.txt
"$PY" -m pip check
"$PY" -B -m unittest
```

Expect `OK` from the offline tests. If pip reports a hash mismatch, check the architecture, Python version and requirements filename. Keep hash verification enabled. The Windows `requirements.txt` uses different wheels.

## 4. Check live playback once

Open the private configuration on the Pi.

```bash
sudoedit /opt/tonie-danza/secrets/tonies.toml
```

Enter your Tonies email as `username` and your password as `password` above `[monitor]`. The file stores them in plaintext. Uncomment the following settings in the existing sections. Keep the other defaults and save the file.

```toml
[playback]
enabled = true
record = true
supabase = false

[battery]
enabled = true
```

**Stop any other watcher first** to avoid recording events twice. Start with no Tonie on the box. From `~/tonie-danza-stage`, install the scripts and start the recorder in the foreground.

```bash
sudo install -m 0644 CheckToniebox.py ToniesFunctions.py SupabaseFunctions.py /opt/tonie-danza/
sudo -u toniedanza /opt/tonie-danza/.venv/bin/python -B -u /opt/tonie-danza/CheckToniebox.py --live --watch
```

Wait for `Subscription accepted. Watching for events.` Place a Tonie on the box, let it play, then remove it. Look for `Playing chapter` followed by a number. Press Ctrl+C to stop this foreground run before starting the service. Check for a nonempty file without printing private records.

```bash
sudo ls -lh /opt/tonie-danza/data/playback/
```

## 5. Start the daemon and enable it at boot

```bash
cd ~/tonie-danza-stage
sudo install -m 0644 tonie-danza.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/tonie-danza.service
sudo systemctl daemon-reload
sudo systemctl enable --now tonie-danza.service
sudo systemctl is-enabled tonie-danza.service
sudo systemctl status tonie-danza.service --no-pager
sudo journalctl -u tonie-danza.service -n 20 -f
```

Look for `enabled`, `active (running)` and the subscription message. Ctrl+C now exits the log viewer only. You can log out. After the next boot, check the current boot's logs with `sudo journalctl -b -u tonie-danza.service --no-pager`.

The recorder appends to `/opt/tonie-danza/data/playback/YYYY-MM-DD.jsonl` each UTC day. Files remain until you remove them. Keep backups private and check free space with `df -h /opt/tonie-danza`. Retained snapshots cannot reconstruct playback missed during downtime.

## Optional Supabase writes

- **New database** — Follow [Supabase setup steps 1–5](SUPABASE_SETUP.md).
- **Existing database** — Add your [writer settings](SUPABASE_SETUP.md#2-prepare-the-private-settings-file) to the Pi configuration. Reuse the writer password and certificate.

### Install the certificate

Place the certificate at `~/tonie-danza-stage/supabase-ca.crt` on the Pi. To transfer it from Windows, open PowerShell in the repository root, set your SSH destination and run the following.

```powershell
$Pi = 'youruser@yourpi.local'
New-Item -ItemType Directory -Path .\secrets -Force | Out-Null
```

Save the certificate as `secrets/supabase-ca.crt`, then copy it to the Pi.

```powershell
ssh $Pi 'install -d -m 700 tonie-danza-stage'
scp .\secrets\supabase-ca.crt "${Pi}:tonie-danza-stage/"
```

On the Pi, install the certificate and edit the existing `[playback]` section. Set `supabase = true` and leave `record = true` to keep local files.

```bash
sudo install -o root -g toniedanza -m 0640 ~/tonie-danza-stage/supabase-ca.crt /opt/tonie-danza/secrets/
sudoedit /opt/tonie-danza/secrets/tonies.toml
```

Restart the service to load the new settings.

```bash
sudo systemctl restart tonie-danza.service
sudo journalctl -u tonie-danza.service -n 30 -f
```

Look for `Supabase playback writes enabled` and `Subscription accepted`. Play a Tonie and [check for a new event](SUPABASE_SETUP.md#7-see-the-results). An active service can keep recording locally during a database outage. To disable database writes, set `supabase = false` and restart.

## Update an existing playback service

### Check which copy is running

Run these read-only checks on the Pi. The supplied unit uses `/opt/tonie-danza`. Copying files into `~/tonie-danza-stage` alone leaves the installed version unchanged, even after a restart.

```bash
sudo systemctl show tonie-danza.service -p User -p WorkingDirectory -p ExecStart -p DropInPaths
pgrep -af '[C]heckToniebox[.]py'
```

Look for a single process using `/opt/tonie-danza/.venv/bin/python` and `/opt/tonie-danza/CheckToniebox.py`. If the script path is relative, check `sudo readlink -f /proc/PID/cwd` using the PID from `pgrep`. The recorder looks for `secrets/` and `data/` beside the script.

- **Running from `/opt`** — Keep the installed virtual environment, credentials, CA and recordings. Continue with the comparison below.
- **Running from home** — Keep the current directory intact. Follow [the migration notes](#migrate-a-recorder-running-from-home) first.

### Compare staging with the installed copy

Use [step 2](#2-stage-the-files) to stage the latest checkout. Compare the three Python files and the unit with the installed copies.

```bash
cd ~/tonie-danza-stage
for file in CheckToniebox.py ToniesFunctions.py SupabaseFunctions.py; do
    cmp "$file" "/opt/tonie-danza/$file" && echo "$file matches"
done
cmp tonie-danza.service /etc/systemd/system/tonie-danza.service && echo "Unit matches"
```

If all four files match, dependencies are current and the service has restarted since installation, skip to [verification and cleanup](#verify-before-removing-staging). If `cmp` reports differences, check which copy is current. Windows line endings can also cause differences.

### Deploy the staged update

Keep a private backup of the installed scripts, unit, overrides and configuration. If `requirements-pi.txt` changed, repeat [step 3](#3-install-python-packages-and-test-offline) from `PY=` in `~/tonie-danza-stage` during a break in playback.

Run the offline tests as your SSH user. Stop if they fail.

```bash
cd ~/tonie-danza-stage
/opt/tonie-danza/.venv/bin/python -B -m unittest
sudo systemctl cat tonie-danza.service
```

If your service already uses `--live --watch` with no other flags, keep your existing settings. For older installations, check the following before switching to the supplied unit.

1. Run `sudoedit /opt/tonie-danza/secrets/tonies.toml`. Check the [feature settings from step 4](#4-check-live-playback-once). Keep `supabase = true` if you already use the database. Preserve your credentials, thresholds and recipients.
2. If a systemd drop-in overrides `ExecStart`, it takes precedence over the supplied unit. Run `sudo systemctl edit tonie-danza.service` and update the override as shown below. Keep the empty `ExecStart=` line to clear the previous command. Preserve unrelated settings.

```ini
[Service]
ExecStart=
ExecStart=/opt/tonie-danza/.venv/bin/python -B -u /opt/tonie-danza/CheckToniebox.py --live --watch
```

Wait for a break in playback, then update the Python files and base unit together. The service will restart automatically after temporary network failures.

```bash
cd ~/tonie-danza-stage
sudo systemctl stop tonie-danza.service
sudo install -m 0644 CheckToniebox.py ToniesFunctions.py SupabaseFunctions.py /opt/tonie-danza/
sudo install -m 0644 tonie-danza.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/tonie-danza.service
sudo systemctl daemon-reload
sudo systemctl enable --now tonie-danza.service
```

### Verify before removing staging

```bash
sudo systemctl is-enabled tonie-danza.service
sudo systemctl status tonie-danza.service --no-pager
pgrep -af '[C]heckToniebox[.]py'
sudo journalctl -u tonie-danza.service -n 30 -f
```

Check the latest startup for `enabled`, `active (running)`, one watcher under `/opt/tonie-danza` and `Subscription accepted`. Ctrl+C exits the log viewer.

Play a Tonie. For local recording, check that today's UTC file grows with `sudo ls -lt /opt/tonie-danza/data/playback/ | head`. For Supabase, [check the latest events](SUPABASE_SETUP.md#7-see-the-results).

Once you've verified the update, check staging for unique files, including hidden files, before removing it. Keep the virtual environment, secrets and data under `/opt/tonie-danza`. Step 2 recreates staging for future updates.

### Migrate a recorder running from home

Keep the old recorder intact until the new service works. If `/opt/tonie-danza` already exists, compare both installations first. Never overwrite same-day playback files.

The examples assume the old recorder runs from `~/tonie-danza-stage`. Substitute its actual directory when copying settings and data.

1. Follow [step 3](#3-install-python-packages-and-test-offline) using Python outside `/home`. Skip `useradd` if `id toniedanza` succeeds. Replace the template copy with the commands below. Skip the certificate for local-only recording.

   ```bash
   cd ~/tonie-danza-stage
   sudo install -o root -g toniedanza -m 0640 secrets/tonies.toml /opt/tonie-danza/secrets/
   sudo install -o root -g toniedanza -m 0640 secrets/supabase-ca.crt /opt/tonie-danza/secrets/
   ```

2. Stop the old service with `sudo systemctl stop tonie-danza.service` or stop a foreground watcher with Ctrl+C. Confirm `pgrep -af '[C]heckToniebox[.]py'` returns no matches. If the old script has a `data/` directory, copy its final recordings and battery marker to the **empty** destination.

   ```bash
   sudo ls -A /opt/tonie-danza/data
   # Continue only if the listing was empty.
   sudo cp -an ~/tonie-danza-stage/data/. /opt/tonie-danza/data/
   sudo chown -R toniedanza:toniedanza /opt/tonie-danza/data
   sudo chmod -R u+rwX,go-rwx /opt/tonie-danza/data
   ```

3. [Deploy the staged update](#deploy-the-staged-update). Skip `systemctl cat` and `systemctl stop` if there was no previous service. Remove old home-directory paths from systemd overrides. Verify the service runs as `toniedanza` in `/opt/tonie-danza`.

If startup fails, stop the new service before restoring the old unit and overrides or resuming the original foreground command. Reload systemd after restoring unit files.

## Operation and recovery

| Task | Command |
| --- | --- |
| Check status | `sudo systemctl status tonie-danza.service --no-pager` |
| Check recent logs | `sudo journalctl -u tonie-danza.service -n 40 --no-pager` |
| Stop until next boot | `sudo systemctl stop tonie-danza.service` |
| Start again | `sudo systemctl start tonie-danza.service` |
| Restart after changing settings | `sudo systemctl restart tonie-danza.service` |
| Stop and disable at boot | `sudo systemctl disable --now tonie-danza.service` |

Temporary network failures during startup or [exhausted connection retries](../README.md#operation-and-recovery) cause exit status 75. The service waits 60 seconds before restarting and signing in again.

Exit codes 1 and 2 stop the service. Check the journal, credentials, certificate, clock, configuration and disk space. After fixing the cause, restart the service.

```bash
sudo systemctl reset-failed tonie-danza.service
sudo systemctl start tonie-danza.service
sudo journalctl -u tonie-danza.service -n 20 -f
```
