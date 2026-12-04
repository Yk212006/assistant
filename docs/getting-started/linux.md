# Linux Install

```bash
curl -fsSL https://open-jarvis.github.io/OpenJarvis/install.sh | bash
```

Tested on: Ubuntu 22.04 / 24.04, Fedora 40, Debian 12, Arch.

## Headless server

The central NICO server does not need a desktop session. Install the server
extras only — desktop, voice and speech extras pull audio/UI packages the
server never uses:

```bash
uv sync --extra server --extra security-signing
```

Deploy it with `sudo jarvis systemd install --yes` (add `--start` to start
now, `--dry-run` to print the steps first); `jarvis systemd status`,
`restart`, `stop` and `uninstall` manage the server and the backup timer,
and removal keeps the user, the environment file and all NICO data. The
[systemd guide](../deployment/systemd.md) covers service permissions, TLS,
the Tailscale bind and the passphrase backups need on Linux. Scheduled
backups run from `deploy/systemd/openjarvis-backup.timer` (same guide).
`nico install` will not create an XDG autostart entry on a host without a
graphical session — it reports the skip and points at the unit file instead.

## Prerequisites

Most distros ship `git` and `curl`. If yours doesn't:

```bash
# Debian / Ubuntu
sudo apt install git curl

# Fedora / RHEL
sudo dnf install git curl

# Arch
sudo pacman -S git curl
```

## NVIDIA / AMD GPU

The installer auto-detects via `nvidia-smi` / `rocm-smi`. Datacenter cards (A100, H100, MI300+) get vLLM as the recommended engine; consumer cards get Ollama (NVIDIA) or Lemonade (AMD).

## See also

- [Full installer reference](install.md)
