# systemd Service (Linux)

OpenJarvis includes a systemd unit file for running the API server as a managed background service on Linux. This provides automatic startup on boot, crash recovery, and integration with standard Linux service management tools.

## Prerequisites

Before installing the service, ensure that:

1. OpenJarvis is installed in a virtual environment at `/opt/openjarvis/.venv` (or adjust paths accordingly).
2. A dedicated `openjarvis` system user exists (recommended for security).
3. An inference engine (such as Ollama) is running and accessible.

Create the user and check out NICO where the units expect it — they run
`/opt/openjarvis/.venv/bin/jarvis` from `/opt/openjarvis`, so the
repository itself lives at `/opt/openjarvis`:

```bash
sudo useradd --system --create-home --home-dir /opt/openjarvis \
    --shell /usr/sbin/nologin openjarvis
sudo git clone https://github.com/open-jarvis/OpenJarvis.git /opt/openjarvis
cd /opt/openjarvis && sudo uv sync --extra server --extra security-signing
```

## Installing the Service

The unit binds `0.0.0.0`, so an **API key is required** — and the unit
declares `EnvironmentFile=/etc/openjarvis/env` (no `-` prefix), so it will
**fail to start** until that file exists with a key. `jarvis systemd install`
creates it (only when it does not exist), together with the service user,
the state directory and the units:

```bash
sudo jarvis systemd install --dry-run   # print the exact steps
sudo jarvis systemd install --yes       # create them, enable, do not start
sudo jarvis systemd install --yes --start   # also start now
sudo jarvis systemd status
```

What it does, in order:

1. Creates the `openjarvis` system user (home `/opt/openjarvis`, no login
   shell) when it is missing, and never touches an existing one.
2. Makes the checkout and `.venv` root-owned and not group/other-writable,
   so the service user can run the server but cannot modify the code it
   executes. `.openjarvis` (config, SQLite databases, logs) stays writable
   and owner-only for the service user.
3. Creates `/etc/openjarvis/env` (0600, root-only) with a new
   `OPENJARVIS_API_KEY` **only when the file is missing**. An existing
   file is never rewritten: the key and `NICO_BACKUP_PASSPHRASE` in it are
   the owner's secrets. A missing passphrase is reported, never generated;
   add `NICO_BACKUP_PASSPHRASE=<12+ characters>` yourself, or every
   scheduled backup fails instead of writing an unencrypted archive.
4. Copies `openjarvis.service`, `openjarvis-backup.service` and
   `openjarvis-backup.timer` to `/etc/systemd/system` (mode 0644, LF
   endings — a CRLF checkout would otherwise reach systemd).
5. Enables `openjarvis.service` and `openjarvis-backup.timer` only. The
   oneshot backup service is installed but not enabled: the timer starts it
   through `Unit=`, and enabling it too would add a second, boot-time
   wake-up. Nothing is started unless `--start` is given.
6. Refuses to enable anything when `/opt/openjarvis/.venv/bin/jarvis` is
   missing — a unit that cannot start is restarted five times and then stays
   failed, which hides the real problem.

Only the `jarvis` version that owns these units can remove them again; see
[Removing the Units](#removing-the-units).

### Manual installation

`systemctl` commands by hand, equivalent to the workflow above (the unit
binds `0.0.0.0`, so the environment file must exist first):

```bash
sudo mkdir -p /etc/openjarvis
echo "OPENJARVIS_API_KEY=$(jarvis auth generate-key)" | sudo tee /etc/openjarvis/env
sudo chmod 600 /etc/openjarvis/env

sudo cp deploy/systemd/openjarvis.service \
        deploy/systemd/openjarvis-backup.timer /etc/systemd/system/
sudo chown -R root:root /opt/openjarvis
sudo systemctl daemon-reload
sudo systemctl enable openjarvis openjarvis-backup.timer
sudo systemctl start openjarvis
```

Clients must send `Authorization: Bearer <key>` on `/v1/*` and `/api/*`
requests. (If you instead bind to `127.0.0.1`, the key is optional and you
can drop the `EnvironmentFile` line.)

Verify it is running:

```bash
sudo systemctl status openjarvis
```

## Service File Reference

The provided unit file at `deploy/systemd/openjarvis.service`:

```ini
[Unit]
Description=OpenJarvis API Server
After=network-online.target tailscaled.service
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=openjarvis
WorkingDirectory=/opt/openjarvis
ExecStart=/opt/openjarvis/.venv/bin/jarvis serve --host 0.0.0.0 --port 8000 --allow-network --allow-insecure-plaintext
Restart=on-failure
RestartSec=5
TimeoutStopSec=20
Environment=HOME=/opt/openjarvis
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/etc/openjarvis/env
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/opt/openjarvis
ReadWritePaths=-/run/tailscale
ProtectHome=true
PrivateTmp=true
UMask=0077

[Install]
WantedBy=multi-user.target
```

The shipped file also enables the remaining `Protect*`/`Restrict*` directives;
the block above lists the ones that change behaviour for a normal install.

### `[Unit]` Section

| Directive     | Value              | Description                                                                 |
|---------------|--------------------|-----------------------------------------------------------------------------|
| `Description` | `OpenJarvis API Server` | Human-readable name shown in `systemctl status` and logs.              |
| `After` / `Wants` | `network-online.target tailscaled.service` | Waits until the host has a usable route, not just a configured interface. Needed when the listener binds a Tailscale address or reaches a remote engine. Ordering after `tailscaled.service` matters because `--tailscale` resolves the tailnet address at startup: without it, a boot where tailscaled starts late fails five times and the unit then stays failed even once the tailnet is up. A host without Tailscale has no such unit, and an `After=` on a missing unit is a no-op. |
| `StartLimitIntervalSec` / `StartLimitBurst` | `300` / `5` | Stops systemd from restarting a service that fails immediately (bad config, missing certificate) forever; it gives up after 5 attempts in 5 minutes instead of spinning. |

### `[Service]` Section

| Directive          | Value                                                              | Description                                                                                     |
|--------------------|--------------------------------------------------------------------|-------------------------------------------------------------------------------------------------|
| `Type`             | `simple`                                                           | The process started by `ExecStart` is the main service process. systemd considers the service started immediately. |
| `User`             | `openjarvis`                                                       | Runs the server as the `openjarvis` user rather than root, limiting the blast radius of any security issue. |
| `WorkingDirectory` | `/opt/openjarvis`                                                  | Sets the working directory for the process. This is where OpenJarvis looks for local files and writes data. |
| `ExecStart`        | `/opt/openjarvis/.venv/bin/jarvis serve --host 0.0.0.0 --port 8000 --allow-network --allow-insecure-plaintext` | The command to start the server. Uses the full path to the `jarvis` binary inside the virtual environment. `--allow-network` acknowledges the wildcard bind; `--allow-insecure-plaintext` is the opt-in for HTTP described above and should be dropped once TLS is configured. |
| `TimeoutStopSec`   | `20` | Sends SIGTERM and gives Uvicorn 20 seconds to finish in-flight requests before the process is killed. |
| `UMask`            | `0077` | Files the server creates (SQLite databases and their `-wal`/`-shm` sidecars, logs, TLS keys, NICO pairing files) are owner-only. This is what the POSIX permission checks in NICO assume. |
| `ProtectSystem` / `ReadWritePaths` | `strict` / `/opt/openjarvis`, `-/run/tailscale` | Mounts the filesystem read-only except NICO's own state directory and, when present, tailscaled's socket. Without that second path the `tailscale` CLI cannot answer under `ProtectSystem=strict`, and `--tailscale` cannot resolve the tailnet address; the `-` prefix ignores it on hosts without Tailscale. |
| `EnvironmentFile`  | `/etc/openjarvis/env` | Supplies `OPENJARVIS_API_KEY` and, on Linux, `NICO_BACKUP_PASSPHRASE` (Linux has no DPAPI fallback, so backups need a passphrase to encrypt). |
| `Environment`      | `PYTHONUNBUFFERED=1` | Startup output reaches journald immediately and in order instead of being lost with the process buffer. |
| `Restart`          | `on-failure`                                                       | Automatically restarts the service if it exits with a non-zero exit code. Does not restart on clean shutdown (`systemctl stop`). |
| `RestartSec`       | `5`                                                                | Waits 5 seconds before attempting a restart, preventing rapid restart loops if the service crashes immediately on startup. |
| `Environment`      | `HOME=/opt/openjarvis`                                             | Sets the `HOME` environment variable so OpenJarvis finds its configuration at `~/.openjarvis/config.toml` (resolving to `/opt/openjarvis/.openjarvis/config.toml`). |

### `[Install]` Section

| Directive    | Value               | Description                                                                                 |
|--------------|---------------------|---------------------------------------------------------------------------------------------|
| `WantedBy`   | `multi-user.target` | The service starts when the system reaches multi-user mode (standard boot target for servers). `systemctl enable` creates a symlink under this target. |

## Configuration Options

### Changing the Bind Address and Port

Edit the `ExecStart` line to change the host or port:

```ini
ExecStart=/opt/openjarvis/.venv/bin/jarvis serve --host 127.0.0.1 --port 9000
```

!!! tip
    Binding to `127.0.0.1` restricts access to localhost only. Use this when running behind a reverse proxy like Nginx or Caddy.

### Setting the Engine and Model

Pass additional flags to `jarvis serve`:

```ini
ExecStart=/opt/openjarvis/.venv/bin/jarvis serve --host 0.0.0.0 --port 8000 --engine ollama --model qwen3:8b
```

### Adding Environment Variables

Add multiple `Environment` directives or use `EnvironmentFile` for complex configurations:

```ini
[Service]
Environment=HOME=/opt/openjarvis
Environment=OPENJARVIS_ENGINE_DEFAULT=vllm
Environment=OPENJARVIS_OLLAMA_HOST=http://localhost:11434
```

Or load from a file:

```ini
[Service]
EnvironmentFile=/opt/openjarvis/.env
```

### Changing the User

If you prefer a different service user, update both the `User` directive and the paths:

```ini
[Service]
User=myuser
WorkingDirectory=/home/myuser/openjarvis
ExecStart=/home/myuser/openjarvis/.venv/bin/jarvis serve --host 0.0.0.0 --port 8000
Environment=HOME=/home/myuser/openjarvis
```

### Using a Configuration File

Ensure the configuration file exists at the path where `HOME` points:

```bash
sudo -u openjarvis mkdir -p /opt/openjarvis/.openjarvis
sudo -u openjarvis cp config.toml /opt/openjarvis/.openjarvis/config.toml
```

The server reads `~/.openjarvis/config.toml` on startup, where `~` resolves from the `HOME` environment variable.

## Headless NICO Server (Tailscale + HTTPS)

The central NICO server needs no graphical session, no PowerShell and no
desktop packages. Install only the server extra:

```bash
sudo -u openjarvis uv sync --extra server --extra security-signing
```

`security-signing` provides `cryptography`, which NICO uses for TLS
certificate generation, HTTPS certificate inspection and passphrase-encrypted
backups. It is not part of `server`, so install it explicitly on the machine
that terminates TLS or creates backups.

Bind the tailnet address instead of the LAN, and serve HTTPS with a
certificate that names that address (or its MagicDNS name):

```ini
ExecStart=/opt/openjarvis/.venv/bin/jarvis serve --tailscale --port 8000 \
    --tls-cert-file /opt/openjarvis/tls/cert.pem \
    --tls-key-file /opt/openjarvis/tls/key.pem
```

`--tailscale` resolves the address at startup (and fails with an actionable
message when the tailnet is down) and refuses a bind policy that was not
authorized. It needs tailscaled's socket, which the unit's
`ReadWritePaths=-/run/tailscale` keeps reachable under `ProtectSystem=strict`. `nico remote tls generate --host <address>` creates a certificate
that includes the address; a certificate without it is rejected by every
phone or desktop client, and the server prints a warning when it starts.

Optional integrations that run on the server:

- **WhatsApp** needs Node.js 22+ on `PATH` (`node`, `npm`); the bridge is
  installed into NICO's own data directory.
- **Browser tools** need Playwright's Chromium. Prefer the distro package
  (`sudo apt install chromium`) or `playwright install chromium`; the bundled
  headless shell has no GPU requirement on Iris Xe.
- **Backups** need `NICO_BACKUP_PASSPHRASE` (12+ characters) in the service's
  environment file. Without it, `nico backup` reports the missing passphrase
  instead of writing an unencrypted archive. Verify and restore an archive
  with `jarvis backup verify <archive> --passphrase-file <file>` and
  `jarvis backup restore <archive> --passphrase-file <file>`; a DPAPI archive
  opens only on the Windows user and machine that wrote it. See
  [Scheduled Backups](#scheduled-backups) for the timer.

Everything else — the scheduler, SQLite persistence, device authentication,
Tailscale address watching, shared conversations and the API — runs in the
plain Python process and is managed by systemd alone. Do not install a desktop
environment to run the server.

## Scheduled Backups

`deploy/systemd/openjarvis-backup.service` runs `jarvis backup schedule`
once: the existing scheduler checks `nico.backup_interval_hours`, creates and
verifies one archive, and rotates older ones. `deploy/systemd/openjarvis-backup.timer`
wakes it every 15 minutes; the cadence itself stays in `config.toml`, so the
timer only decides *when to check*, never what the interval is.

`sudo jarvis systemd install --yes` installs both units beside the
server unit and enables the timer (it does not start it). By hand:

```bash
sudo cp deploy/systemd/openjarvis-backup.service \
        deploy/systemd/openjarvis-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openjarvis-backup.timer
```

Check it:

```bash
systemctl list-timers openjarvis-backup.timer
systemctl status openjarvis-backup.timer
journalctl -u openjarvis-backup.service -n 50
```

Run one backup by hand (same unit, same environment, same permissions):

```bash
sudo systemctl start openjarvis-backup.service
```

Configuration and guarantees:

- `nico.backup_dir` must exist (the external SSD);
  `nico.backup_interval_hours` enables the schedule (`0` disables it, and the
  timer then runs a no-op check); `nico.backup_keep` caps the retained
  archives.
- `Persistent=true` runs a missed window once after downtime. A still-running
  backup is never started twice: systemd never runs a `Type=oneshot` unit
  concurrently.
- The passphrase is read from `NICO_BACKUP_PASSPHRASE` in
  `/etc/openjarvis/env` (never from the command line), and the archive and
  temporary files are owner-only (`UMask=0077`, 0600 writes).
- The unit logs to journald (`SyslogIdentifier=openjarvis-backup`); an
  unplugged SSD, a missing passphrase or a verification failure is a failed
  unit visible in `systemctl --failed` and `journalctl -u openjarvis-backup`.
- The backup runs beside the server: SQLite's online backup API copies every
  database consistently while the server keeps serving; the server is not
  stopped or restarted.
- `ProtectSystem=full` (not `strict`) is deliberate: the archive is written
  to `nico.backup_dir`, which may be an external SSD under `/media`,
  `/run/media`, `/mnt` or a home directory.

The timer is not installed by `nico install`; enabling it is the systemd
deployment step (`jarvis systemd install --yes`).

Restore an archive on any platform (AES-256-GCM):

```bash
jarvis backup verify  <archive> --passphrase-file /etc/openjarvis/backup.passphrase
jarvis backup restore <archive> --passphrase-file /etc/openjarvis/backup.passphrase
```

A Windows DPAPI archive can only be restored on the same Windows user and
machine that wrote it; re-create it with `NICO_BACKUP_PASSPHRASE` to make it
portable. See [Backup and Migration](backup-migration.md) for what a backup
contains, the transactional restore and a full Windows → Linux migration.

A scheduled run that finds another backup in progress (a manual
`jarvis backup schedule` beside the timer) reports it and writes nothing: a
lock file in `nico.backup_dir` keeps two runs from rotating the same
directory at once, and a lock older than six hours is treated as left by a
killed run and broken once.

## Removing the Units

```bash
sudo jarvis systemd uninstall --dry-run   # print the exact steps
sudo jarvis systemd uninstall --yes       # stop, disable, remove the files
```

Removal stops and disables `openjarvis.service` and
`openjarvis-backup.timer`, stops a running backup, and deletes only the
three unit files and their `systemctl enable` symlinks. It deliberately
keeps:

- the `openjarvis` service user,
- `/etc/openjarvis/env` (the API key and backup passphrase),
- the checkout and `.venv`,
- `.openjarvis` (config, SQLite databases and their `-wal`/`-shm`
  sidecars, logs), and `tls/`,
- every archive in `nico.backup_dir`.

Deleting NICO state stays a separate, explicit decision on the owner's own
directories: `jarvis install uninstall --purge --yes` (irreversible).

## Viewing Logs

OpenJarvis logs are captured by journald. View them with `journalctl`:

```bash
# View all logs for the service
sudo journalctl -u openjarvis

# Follow logs in real time
sudo journalctl -u openjarvis -f

# View logs since the last boot
sudo journalctl -u openjarvis -b

# View logs from the last hour
sudo journalctl -u openjarvis --since "1 hour ago"

# View only error-level messages
sudo journalctl -u openjarvis -p err
```

## Managing the Service

### Start, Stop, and Restart

`jarvis systemd start|stop|restart` runs the commands below on the server
and the backup timer (restart leaves the timer running) — see
`jarvis systemd --help`. By hand:

```bash
# Start the service
sudo systemctl start openjarvis

# Stop the service
sudo systemctl stop openjarvis

# Restart the service (stop + start)
sudo systemctl restart openjarvis

# Reload configuration without full restart (sends SIGHUP)
sudo systemctl reload-or-restart openjarvis
```

### Check Status

```bash
sudo systemctl status openjarvis
```

Example output:

```
● openjarvis.service - OpenJarvis API Server
     Loaded: loaded (/etc/systemd/system/openjarvis.service; enabled; preset: enabled)
     Active: active (running) since Fri 2026-02-21 10:00:00 UTC; 2h ago
   Main PID: 12345 (jarvis)
      Tasks: 4 (limit: 4915)
     Memory: 256.0M
        CPU: 1min 23s
     CGroup: /system.slice/openjarvis.service
             └─12345 /opt/openjarvis/.venv/bin/python /opt/openjarvis/.venv/bin/jarvis serve --host 0.0.0.0 --port 8000
```

### Enable and Disable on Boot

```bash
# Enable automatic start on boot
sudo systemctl enable openjarvis

# Disable automatic start on boot
sudo systemctl disable openjarvis
```

### Apply Changes After Editing the Unit File

After modifying `/etc/systemd/system/openjarvis.service`, reload the systemd daemon and restart the service:

```bash
sudo systemctl daemon-reload
sudo systemctl restart openjarvis
```

### Updating NICO

Update as root, never as the service user, so the checkout and `.venv`
stay root-owned:

```bash
sudo jarvis install update --apply   # git pull + uv sync in /opt/openjarvis
sudo jarvis systemd restart
```

## Running Alongside Ollama

If Ollama is also managed via systemd, you can add an ordering dependency so the OpenJarvis service waits for Ollama to start:

```ini
[Unit]
Description=OpenJarvis API Server
After=network.target ollama.service
Requires=ollama.service
```

| Directive  | Description                                                              |
|------------|--------------------------------------------------------------------------|
| `After`    | Ensures OpenJarvis starts after Ollama.                                  |
| `Requires` | If Ollama fails to start, OpenJarvis will not start either.              |

!!! note
    Use `Wants` instead of `Requires` if you want OpenJarvis to start even when Ollama is unavailable (for example, if you plan to start Ollama manually later).
