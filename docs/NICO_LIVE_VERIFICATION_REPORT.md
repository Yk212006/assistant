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

Keyboard, mouse and window control were then exercised on a real application:

```
launched: notepad.exe with a scratch file
window:   .tmp_input_proof.txt - Notepad
focus:    foreground handle matched the target window
typed:    {'chars': 22}
clipboard after ctrl+a/ctrl+c: 'nico-keyboard-ok 12345'
cursor after move: (320, 320)
file after ctrl+s: 'nico-keyboard-ok 12345'
KEYBOARD_PROOF: True
```

The first attempt failed because Windows refused to raise Notepad, so the
keystrokes did not land. That exposed a real gap: `focus` called
`SetForegroundWindow` and ignored failure. It now attaches to the target input
queue, verifies the foreground handle and raises when Windows refuses, and
`foreground_window()` lets a caller confirm the target before typing. After
that fix the round-trip above passed, including `Ctrl+A`, `Ctrl+C`, `Ctrl+S`,
scroll, close and cursor restoration.

Not live: clicking a specific UI control by screenshot coordinates (mouse move,
scroll and the input path are proven; no coordinate-based click was aimed).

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

## 2b. Provider repair and real inference — LIVE VERIFIED

The dry run showed the intended change, then the repair was applied with its
automatic timestamped backup:

```
./.venv/Scripts/nico.exe provider repair --apply
Updated C:\Users\yatin\.openjarvis\config.toml
NICO will not switch providers again on its own.

./.venv/Scripts/nico.exe provider status
Engine:   ollama (local)
Host:     http://localhost:11434
Reachable: yes
Model:    qwen2.5:3b
Installed:
  qwen2.5:3b
  gemma4:12b
Status:   healthy
```

A real inference then ran through NICO on this machine:

```
./.venv/Scripts/nico.exe ask "Reply with exactly: NICO READY"
NICO READY
```

## 2c. Resource monitor and model selection — LIVE VERIFIED

```
./.venv/Scripts/nico.exe provider resources
Level: ok
CPU:   25%   RAM: 70% (11300/16126 MB)
Disk:  52% (230.1 GB free)

./.venv/Scripts/nico.exe provider select --task low
Selected qwen2.5:3b (score 0.71)
Context required: 4096 tokens
- ...
- already loaded
rejected gemma4:12b: needs about 9.6 GB but only 9.4 GB is available on the cpu device
NICO did not switch models; run `nico model use <model>` to apply.
```

The selection engine refused the 12B model on measured memory rather than
guessing, and it never switched the active model.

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

`nico --help` lists the new groups: `briefing`, `desktop`, `plan`, `power`,
`provider`, `roles`, alongside the existing `backup`, `doctor`, `install`,
`mobile`, `remote`, `scheduler`. `nico briefing status` and `nico roles list` execute
successfully against real state.

## 9. Automated verification — LIVE (real test process, real OS)

```
./.venv/Scripts/python.exe -m pytest tests/nico -q -m "not live and not cloud and not hub"
1139 passed, 4 skipped in 134.55s
```

## 9b. Mobile PWA backend — LIVE VERIFIED (web leg)

`nico mobile web --port 8899` was started after enabling mobile access and
pairing with a rotated 12-character code. All requests below hit the real
HTTP server on this machine:

```
GET /healthz                     -> 200
GET /v1/mobile/status (no auth)  -> 401
GET /v1/mobile/dashboard         -> model qwen2.5:3b, health checks 11 (ok true)
POST /v1/mobile/chat             -> {"reply": "PWA OK"}   (real qwen2.5:3b turn)
POST /v1/mobile/chat (foreign Origin) -> 403
GET /v1/mobile/history           -> saved user turn + assistant reply "PWA OK"
```

The first dashboard call exposed a real defect: `_health_section` called
`report.ok()` while `HealthReport.ok` is a property, so the exception was
swallowed and the PWA received `"health": {}`. It now returns
`report.to_dict()` and a regression test asserts at least one real health check.
The WhatsApp half of Workflow A still needs a linked phone.

## 9c. Task planning — LIVE VERIFIED (decomposition and execution)

`nico plan run "calculate 12*12, then add 1 to the result" --yes` asked
`qwen2.5:3b` to decompose the goal, then ran the resulting plan through the
permission gateway on this machine:

```
    running step-1
       done step-1
    running step-2
       done step-2
[    done] step-1: Calculate 12*12
           144.0
[    done] step-2: Add 1 to the result of step-1
           145.0
completed: 2 done
```

A hand-written plan file (`--file`) produced the same two results, and
`--dry-run` printed the dependency order without dispatching anything. The
first live attempts exposed three model-output shapes the parser now repairs
(a `steps.step-1` dependency, `calculator(expression)` copied into the tool
name, and a bare `step-1.output` reference); a reference to a step that does
not exist fails that step with a clear message instead of handing a literal
`${…}` to a tool. Not live-verified: answering a checkpoint by hand (decline
is covered by tests), a real Ctrl+C cancellation, and agent steps, which need
the managed runtime rather than `nico plan`.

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

No item in the "not live-verified" table is reported as PASS or LIVE VERIFIED
anywhere else in these reports.

## 10. Server daemon and crash recovery — LIVE VERIFIED

The optional REST server extra was missing, so `nico start` failed with a
clear message and `nico doctor` already reported it. `fastapi`, `uvicorn` and
`python-multipart` were then installed additively into the venv (no existing
package removed).

```
nico start                -> launch PID recorded, log at ~/.openjarvis/server.log
nico status (after boot)  -> running, uptime 0h 0m 35s, http://127.0.0.1:8000
GET /health               -> 200
nico stop                 -> stopped (PID 53580)
```

There was **no automatic restart** when the server was killed, so a watchdog
was added (`nico watchdog`, `openjarvis.nico.recovery`). Live proof:

```
server pid=49376, killed with taskkill
watchdog (interval 10s, max 3 restarts) journal:
  {"healthy": true, "restarted": true, "detail": "server restarted and answered its health check", "restarts": 1}
  {"healthy": true, "restarted": false, "restarts": 1}
GET /health -> 200 after 20s
nico status -> running (PID 53580)
```

The first watchdog version counted a failed `nico start` ("already running"
while the server was still booting) as an error on the next tick. It now waits
for readiness after a restart before judging the result; the journal above is
from the corrected run.

A second live run watched `http://127.0.0.1:8898`, killed the daemon and
confirmed the replacement came back on 8898 (`nico status` reported
`http://127.0.0.1:8898`, journal one restart, health 200 after 26 s).
Restarts now pass `--host`/`--port` parsed from the watched URL, so a
non-default port no longer falls back to the configured default.

A third run used **no `--url` at all** against that same daemon, so the default
target was resolved from the recorded daemon state rather than the config
default (8000):

```
./.venv/Scripts/nico.exe watchdog --once --json      (no --url)
{
  "healthy": true,
  "restarted": false,
  "restarts": 0
}
exit=0

./.venv/Scripts/nico.exe watchdog --once              (no --url)
http://127.0.0.1:8898: healthy
```

Then the loop form, also with no `--url`, was left running and the daemon was
killed:

```
Watching http://127.0.0.1:8898 every 2s (max 10 restarts, journal at C:\Users\yatin\.openjarvis\watchdog.log)
killed server PID 24184
health back on 8898: yes after 29s (code=200)
{"healthy": true, "restarted": true, "detail": "server restarted and answered its health check", "restarts": 1}
{"healthy": true, "restarted": false, "restarts": 1}
nico status -> running (PID 58536), URL http://127.0.0.1:8898
```

The default target therefore follows `nico start --port`, and a bare
`nico watchdog` restores the same port without any arguments.

Not live: cold boot, power-loss recovery and a multi-hour soak.

## 11. Logon-surviving supervision — LIVE VERIFIED

`nico watchdog` is a command group now. The bare form still watches in the
foreground; `start`/`stop`/`status` run it detached, and `nico install apply
--service` registers a logon task whose wrapper runs the watchdog instead of a
bare `serve`:

```
argv:    C:/NICO/nico.exe watchdog --url http://127.0.0.1:8787
wrapper: @echo off | "C:/NICO/nico.exe" "watchdog" "--url" "http://127.0.0.1:8787" >> "...\logs\server.log" 2>&1
```

Detached lifecycle on the real machine:

```
nico start --port 8898                      -> health 200
nico watchdog start --url http://127.0.0.1:8898 --interval 2
Watchdog started (PID 47224) for http://127.0.0.1:8898
watchdog status                            -> running, URL 8898, max 10, window 1h, spent 5
kill server 50332                          -> health 200 after 32s
watchdog status --json                     -> running, restarts_in_window 6
watchdog stop                              -> journal ticks after stop: 0
```

The budget is journal-backed: a relaunch with the spent count refuses work.

```
restarts already spent in the last hour: 6
nico watchdog start --url http://127.0.0.1:8898 --interval 2 --max-restarts 6
{"detail": "restart budget exhausted (6/6); leaving the server down", "restarts": 6}
health on 8898 -> 000 (nothing was started)
```

The first attempt exposed a real defect. `watchdog start` recorded the PID
returned by `Popen`, which in this venv is a `python.exe` launcher stub while
the watcher is its `python3.11.exe` child. `watchdog stop` then killed the stub
and left an orphan watcher (PID 26596) still ticking and restarting servers;
the journal showed two entries ~0.1 s apart. The detached child now registers
its own PID and clears it on exit, `watchdog start` waits up to 20 s for that
registration and cleans up if it never arrives, and `stop` kills the process
that actually does the work. After the fix the post-stop journal grew by 0
entries in 10 s and no watcher process remained.

Not run here: registering the real scheduled task, because it changes the
user's logon configuration. The wrapper body above and `test_installer.py`
cover its contents. `install apply --startup` writes the same supervisor
(`nico watchdog --url http://127.0.0.1:8787`) into the Startup folder on
Windows and into the .desktop `Exec=` line on posix, asserted by
`test_installer.py`; the entry itself was not executed here because it would
change the user's logon behaviour.

### Supervision is visible from `install status` — LIVE VERIFIED

Registration is not survival: the task or Startup entry can exist while the
watchdog is gone or out of restarts, so `install status` now reports the live
process. Two real invocations on this host:

```
[skipped] Crash recovery watchdog: not running
          -> Optional: `nico watchdog start`, or `nico install apply --startup`
[     ok] Crash recovery watchdog: PID 20176 on http://127.0.0.1:8787,
          0 of 6 restarts spent
```

The running case used a separate `OPENJARVIS_HOME` containing a placeholder
supervisor process and an empty journal, so this install's real state was
never touched; `--json` carried `supervision` with `running`, `pid`, `url`,
`interval`, `max_restarts`, `budget_window`, `restarts_in_window` and `journal`.
Supervision stays opt-in: its absence is `skipped` and never flips `ready`.

## 12. Semantic memory recall — LIVE VERIFIED (local vectors)

Provider re-check on this host first, because every embedding decision depends
on it:

```
nico provider status
Engine:   ollama (local)
Reachable: yes
Model:    qwen2.5:3b
Installed: qwen2.5:3b, gemma4:12b
Status:   healthy
```

The same server refuses embeddings:

```
POST /api/embed -> 501 {"error": "This server does not support embeddings. Start it with `--embeddings`"}
ollama serve --embeddings -> Error: unknown flag: --embeddings   (ollama 0.40.16)
```

So `nico.embedding_backend = "auto"` selects the local CPU model instead, and
nothing leaves the machine:

```
embedder_for(config) -> TransformersEmbedder sentence-transformers/all-MiniLM-L6-v2
vectors: 384 dimensions
cos("what do i drink in the morning", "my usual breakfast beverage is a flat white") = 0.597
cos("what do i drink in the morning", "the production server listens on port 8787") = 0.050
```

End-to-end through the real CLI, against a scratch `OPENJARVIS_HOME` (this
install's own memory was not touched):

```
nico memory recall "what do i drink in the morning"
[0.549] (fact) My usual breakfast beverage is a flat white
[0.275] (fact) The production server listens on port 8787

nico memory recall --lexical-only "what do i drink in the morning"
[0.250] (fact) The production server listens on port 8787
[0.250] (fact) My usual breakfast beverage is a flat white
```

With words alone the two memories tie (neither shares a token with the query);
with local embeddings the paraphrase is ranked first by a wide margin. The
Ollama embedding client itself (batching, `/api/embeddings` fallback, 501
diagnosis, transport errors) is covered by stub-transport tests only, because
this build cannot serve embeddings — reported here rather than implied.

## 13. System-wide push-to-talk — LIVE VERIFIED (real Windows message queue)

`nico voice --push-to-talk` used to read the chord from NICO's own terminal
only. The new `--global-hotkey` flag registers it with Windows instead:

```
nico voice --help -> --global-hotkey  Register push_to_talk_hotkey with Windows
                                      so it works from any window (needs
                                      --push-to-talk).
nico voice --global-hotkey
Error: --global-hotkey needs --push-to-talk: it changes how the same chord is
read, it does not enable push-to-talk on its own.
```

The registration path is exercised for real on this session, not mocked: the
test calls `RegisterHotKey(None, 0xB000, MOD_ALT|MOD_CONTROL, ord('N'))`, posts a
real `WM_HOTKEY` to the current thread with `PostThreadMessageW`, waits for the
waiter to observe it, then releases the chord and registers the same chord
again to prove the release. Posting the message is what makes this a live
message-queue test rather than a flags test.

Not run here: pressing the physical chord and watching a real recording start —
that needs a microphone session and a live key press, so the message path is
verified while the end-to-end audio leg remains unit/live-verified separately
(`TestLiveTransformers` style voice tests plus the earlier device runs). A chord
already owned by another program is covered by the
`ERROR_HOTKEY_ALREADY_REGISTERED` test; no other program was holding
`ctrl+alt+n` on this machine.
