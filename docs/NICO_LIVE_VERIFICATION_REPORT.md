# NICO Live Verification Report

Date: 2026-11-19
Host: Windows 11, `.venv` Python 3.11.9, current user session
Rule applied: a command only counts here if it was actually executed on this
machine in this session and its output is quoted below.

## 1. Desktop automation — LIVE VERIFIED (read paths, clipboard)

```
clipboard set : {'chars': 18}
clipboard get : {'text': 'nico-live-check-42', 'chars': 18, 'truncated': False}
processes     : 276 AggregatorHost
windows       : 4 Settings
apps          : 142 brave
```

This is the real Win32 clipboard, a real process table, real top-level windows
and the real Start Menu index. The first live attempt failed with
`Could not lock clipboard memory`; the cause was a 64-bit handle truncation in
ctypes and it was fixed before the successful run above.

Not live: synthetic keystrokes/clicks into a user window (deliberately not
injected into your desktop), application launch/close beyond the index read.

## 2. Provider diagnostics — LIVE VERIFIED against the real broken config

```
Config:   C:\Users\yatin\.openjarvis\config.toml
Engine:   llamacpp (local)
Model:    (none)
Issues:
  - The configured engine 'llamacpp' does not expose a health probe here; NICO cannot confirm it is running.
  - No model is selected (nico.default_model is empty).
Suggestions:
  - Start that engine's server, or switch to Ollama with `nico provider repair`.
  - Run `nico model use <model>` after listing models.
```

This reproduces the audit's configuration defect without changing it. No model
inference was run, because no valid local model is configured on this host.

## 3. RBAC — LIVE VERIFIED (real policy file)

```
Policy: C:\Users\yatin\.openjarvis\nico_rbac.json
Lockdown: off
administrator      max_risk=high       rank=80
automation         max_risk=low        rank=30
owner              max_risk=critical   rank=100
read_only          max_risk=read_only  rank=20
restricted_user    max_risk=low        rank=40
trusted_device     max_risk=medium     rank=60
```

## 4. Briefing schedule — LIVE VERIFIED (status surface)

```
Enabled:  no
Window:   08:00–00:00
In window: no
Schedule: 0 8-23 * * * (hourly)
Sources:  gmail, gcalendar, google_tasks, github_notifications, weather
```

The "in window: no" is correct for the time the command ran; the window and
cron expression are the requested 08:00–00:00 hourly schedule. Delivery was not
attempted because no WhatsApp contact is linked and the feature is off.

## 5. Power monitoring — LIVE VERIFIED (real battery)

```
Source:    windows-battery
Power:     AC 94%
Monitoring: off
Action:    disabled (UPS monitoring is off (nico.ups_enabled = false))
```

Real WMI battery data; no shutdown was triggered.

## 6. Backup status — LIVE VERIFIED (unconfigured state is truthful)

```
Directory: (not configured)
Enabled:   no
Archives:  0 (keep 7)
```

## 7. TLS — LIVE VERIFIED inside the test suite

`tests/nico/test_tls.py` generates a certificate and completes a real HTTPS
request to the mobile server's `/healthz` over a TLS socket. It is not a mocked
transport test.

## 8. CLI surface — LIVE VERIFIED

`nico --help` lists the new groups: `briefing`, `desktop`, `power`, `provider`,
`roles`, alongside the existing `backup`, `doctor`, `install`, `mobile`,
`remote`, `scheduler`. `nico briefing status` and `nico roles list` execute
successfully against real state.

## 9. Automated verification — LIVE (real test process, real OS)

```
./.venv/Scripts/python.exe -m pytest tests/nico -q
769 passed, 3 skipped in 38.91s
```

## Not live-verified, and why

| Area | Status | Missing dependency |
|---|---|---|
| Gmail/Calendar/Drive/Tasks send and write | ACCOUNT REQUIRED | Google OAuth consent on this host |
| GitHub branches/commits/PRs/reviews | ACCOUNT REQUIRED | GitHub token + disposable repository |
| WhatsApp send/receive and voice notes | ACCOUNT REQUIRED | Linked WhatsApp account (QR handshake) |
| Home Assistant automation apply | HARDWARE REQUIRED | Reachable authorized HA instance |
| Shopping price fetch and cart flow | ACCOUNT REQUIRED | Amazon PA-API or Flipkart affiliate keys |
| UPS safe shutdown | HARDWARE REQUIRED | UPS + configured shutdown command |
| External SSD backup destination | HARDWARE REQUIRED | Mounted external SSD |
| Tailscale remote path | HARDWARE REQUIRED | Tailscale client/tailnet |
| iPhone / Android PWA install | HARDWARE REQUIRED | Physical devices |
| 24/7 reliability, cold boot, power loss | HARDWARE REQUIRED / NOT RUN | Reboot window and soak time |
| Keyboard/mouse injection into a real app | NOT RUN | Would require taking over the user's session |

No item in the "not live-verified" table is reported as PASS or LIVE VERIFIED
anywhere else in these reports.
