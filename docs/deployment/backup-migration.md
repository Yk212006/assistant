# Backup and Migration

A NICO backup is an authenticated container: a ZIP of the state files with a
manifest of SHA-256 hashes, encrypted as a whole with AES-256-GCM under a
scrypt-derived key, or with Windows DPAPI when no passphrase is given. Only a
passphrase archive moves between machines; a DPAPI archive opens only for the
Windows user on the machine that wrote it.

## What a backup contains

Everything persistent under the NICO home (`~/.openjarvis`, or
`/opt/openjarvis/.openjarvis` under the systemd unit), including:

- configuration (`config.toml`) and the memory files (`MEMORY.md`, `USER.md`);
- conversation history (`sessions.db`, `nico_shared.db`) and long-term memory
  (`memory.db`, `memory_facts.jsonl`);
- the device registry, mobile state and the pairing file;
- approvals (`approvals_gateway.db`, `approvals.db`), the audit log
  (`audit.db`), the task registry (`agents.db`), the scheduler
  (`scheduler.db`) and automations (`operators/`);
- learned skills (`skills/`, `learning/skills/`);
- integration settings, including secrets: `credentials.toml`,
  `cloud-keys.env`, `.vault_key` and the WhatsApp auth directory.

Secrets are included on purpose: a restore without integration credentials
would leave NICO unable to reach the services it is configured for. They are
only ever inside the encrypted payload, and are restored owner-only (0600).

Excluded (runtime, re-created on demand): `cache/`, `logs/`, `runtime/`,
`skill-cache/`, `backups/`, the WhatsApp bridge's `node_modules/`, SQLite
`-wal`/`-shm` sidecars (the online backup API copies a consistent database
instead), `.pid` files, `version-check.json` and temporary files. A single
file larger than 256 MB is skipped and listed under `skipped` in the report
and the manifest, rather than silently dropped.

## The coverage contract

`backup.py` names every persistent component in `KNOWN_STATE` (configuration,
identity, memory, conversations, approvals, agents, scheduler, devices,
access control, integrations, skills, WhatsApp auth, recipes and templates,
automation, diagnostics, connector state and power state). The selection is
checked against that contract instead of assumed:

- application trees are the only directories pruned (`node_modules`, virtual
  environments); every other directory is walked, so a database a component
  stored under `cache/` is still copied instead of being dropped by a
  directory-level rule;
- `PROTECTED_STATE_NAMES` is never excluded: a credential or database with
  one of those names stays inside the encrypted archive wherever it lives;
- a file the contract does not name is still copied and listed under `review`
  in the report and the manifest, and a state-looking file (`*.db`,
  `*.sqlite`, `*.sqlite3`, `*.jsonl`) inside a runtime directory is listed
  under `shadowed` (reported, not copied). `jarvis backup create` prints
  both, and `coverage()` shows how each file was classified.

A newly introduced persistent component therefore ends up in `review` (or
`shadowed`) until the contract is updated deliberately, instead of being
silently trusted as a cache.

## Create and verify (on the old machine)

```bash
# 12+ characters; read without echoing, kept owner-only, and never passed
# as an argument (arguments are visible in a process list and in history).
read -rs PASSPHRASE
umask 077 && printf '%s\n' "$PASSPHRASE" > "$HOME/.nico-passphrase"

jarvis backup create --out D:/backups/nico-migration.nico-backup \
    --passphrase-file "$HOME/.nico-passphrase"
jarvis backup verify D:/backups/nico-migration.nico-backup \
    --passphrase-file "$HOME/.nico-passphrase"
rm -f "$HOME/.nico-passphrase"
```

A passphrase archive on Windows must be created with the passphrase
supplied; without it NICO writes a DPAPI archive, which cannot leave the
machine. `jarvis backup inspect <archive>` shows the cipher without the
passphrase.

## Install on the clean Linux machine

Follow the [systemd guide](systemd.md): create the user, check out NICO and
install the server extras, then in `/etc/openjarvis/env` set
`OPENJARVIS_API_KEY` and `NICO_BACKUP_PASSPHRASE` (the same passphrase the
archive was created with). `jarvis systemd install --yes` creates that file
with a new API key when it does not exist; add the passphrase to it.

## Restore

Stop the server first: restoring replaces SQLite files that a running server
holds open.

```bash
sudo systemctl stop openjarvis
# Read the passphrase without echoing it, keep the file owner-only, and
# hand it to the service user (the same user the unit runs as).
read -rs PASSPHRASE
umask 077 && printf '%s\n' "$PASSPHRASE" > "$HOME/.nico-restore-passphrase"
sudo install -m 0400 -o openjarvis -g openjarvis \
    "$HOME/.nico-restore-passphrase" /opt/openjarvis/.restore-passphrase
rm -f "$HOME/.nico-restore-passphrase"

sudo -u openjarvis /opt/openjarvis/.venv/bin/jarvis backup restore \
    /path/to/nico-migration.nico-backup \
    --passphrase-file /opt/openjarvis/.restore-passphrase \
    --force
sudo rm -f /opt/openjarvis/.restore-passphrase
sudo systemctl start openjarvis
```

`--force` is required when a fresh install already wrote `config.toml`
(run by `jarvis init` or the first start): without it NICO refuses to
replace existing state. The restore is transactional:

1. the archive is opened and every entry is hash-checked before anything on
   disk changes, so a wrong passphrase, a corrupt archive or an incompatible
   version leaves the installation untouched;
2. every entry is written to a staged file beside its destination and
   hash-checked again from disk;
3. only then is each file replaced, keeping the previous version until all of
   them landed and were read back. A failure (a full disk, a locked file, an
   interrupted process) puts the previous state back.

A killed restore can leave `.nico-restore` (staged, removed on the next run)
or `.nico-pre-restore` (the previous version of a replaced file, kept on
purpose). Check for the latter before starting NICO again.

## Verify after the restore

```bash
sudo -u openjarvis /opt/openjarvis/.venv/bin/jarvis health
sudo -u openjarvis /opt/openjarvis/.venv/bin/jarvis backup status
```

Check that conversations, memory (`MEMORY.md`, `memory_facts.jsonl`), the
device registry and the integration credentials are present, and that the
Tailscale/phone pairing still works. Then re-enable the backup timer if the
new machine is the new server (`jarvis systemd install --yes`).

## Limits

- A DPAPI archive cannot be restored on Linux. The error says so; re-create
  the archive on Windows with `NICO_BACKUP_PASSPHRASE`.
- Backup versions this build does not read are rejected by name, not guessed
  at.
- Restoring into the *running* installation is not supported: stop the
  server, or restore into a different directory with `--home`.

## Disk-space pre-check

Before a backup is created, NICO estimates what it will need (the size of the
selected state, grown for the base64 container, the ZIP payload and the temporary
copy, plus a fixed safety margin) and measures the free space on the filesystem of
the nearest existing ancestor of the destination — a backup directory on another
mount is measured there, never against the NICO home. If the space cannot be
measured or does not fit, the backup is refused with the estimate and the free
space, before any database is snapshotted into memory. NICO never deletes an
existing backup to make room; rotation is a separate, explicit step. A restore
runs the same check before it stages a single file (it needs about twice the
payload because it keeps the previous version of each replaced file until the whole
set has landed), so a refused restore leaves the existing state untouched.

Discovery now uses a single walk of the NICO home for the selection, the
classification and the review reports, so the archive and the report always
describe the same snapshot.
