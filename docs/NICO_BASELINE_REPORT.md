# NICO Baseline Report

Date: 2026-11-19
Branch: `feature/nico-complete-remediation` (created from `nico/phase-0-2-foundation`, `df4ecef`)
Host: Windows 11, Python 3.11.9 (`.venv`), uv 0.13.9, 16 GB RAM class laptop

This report records the repository state **before** the remediation work in this
session. It is a fresh measurement, not a copy of an earlier run.

## Command actually run

```
./.venv/Scripts/python.exe -m pytest tests/nico -q
```

## Result

| Metric | Count |
|---|---|
| Passed | 651 |
| Failed | 0 |
| Skipped | 3 |
| Errors | 0 |

The three skips are environment-gated (no linked WhatsApp account, no optional
hardware/voice device paths); they are not tests disabled for convenience.

## Repository facts established during the audit pass

- The NICO package is layered on the existing OpenJarvis engine; `nico` and
  `jarvis` share one Click group, so no second assistant exists.
- Existing modules inspected: `nico/{identity,profile,health,memory,voice,voice_session,models,desktop,browser,research,google,github,shopping,home_assistant,whatsapp,mobile,mobile_web,remote,backup,autonomy,scheduler,installer}.py`,
  `security/{permission_gateway,capabilities,browser_guard,data_boundary_audit,memory_privacy}.py`,
  `tools/*`, `connectors/*`, `cli/*`.
- The universal gateway, five risk tiers, approval TTL/single-use rules, audit
  log and fail-closed defaults already existed and were preserved unchanged in
  behaviour.
- The baseline suite is green, so every later failure in this session is a real
  regression introduced by the work, not inherited noise.

## Existing defects found before changes

1. **Live provider configuration is broken on this machine.**
   `~/.openjarvis/config.toml` selects `llamacpp` with an empty model. Live
   verification of the new diagnostics (`nico provider status`) reproduces it:
   engine `llamacpp`, model `(none)`, no health probe, and a suggestion to
   switch to Ollama or start the engine server. Nothing silently changed the
   provider.
   *Resolved later in this branch*: `nico provider repair --apply` kept a
   timestamped backup and switched to Ollama; `provider status` now reports
   healthy and a real `qwen2.5:3b` inference succeeded. See
   `NICO_LIVE_VERIFICATION_REPORT.md`.
2. **Desktop input was incomplete.** Keyboard/mouse/clipboard plumbing was
   absent, and there was no window manager, process control, app index or file
   management surface. The pre-existing `desktop` tools only covered
   inspection, screen capture and launching one path.
3. **Google/GitHub writes were read-mostly.** Sending, drafting, calendar
   create/update/delete, Drive upload/move/trash, Tasks writes, repository and
   branch creation, file commits, PR create/review and branch deletion did not
   exist.
4. **No RBAC.** Only agent capability policies existed; there were no roles,
   inheritance, device/user permissions, revocation, lockdown or audit of role
   changes.
5. **No scheduled backup, SSD detection, rotation, UPS evaluation or power
   journal.** `nico backup` only created/restored on demand.
6. **Browser downloads were globally blocked and uploads did not exist.**
7. **No dashboard endpoint or PWA status surface.** Health was CLI-only.
8. **Mobile transport was plain HTTP only.**
9. **WhatsApp had no voice-note handling and only in-memory duplicate
   protection.**
10. **No hourly briefing schedule** and no substantive briefing builder.
11. **No Home Assistant automation CRUD** and no shopping price watch or cart
    preparation.

## Environment limitations at baseline

- No Google OAuth consent, GitHub token/throwaway repo, linked WhatsApp phone,
  Home Assistant instance, Tailscale tailnet, external SSD or UPS were
  available to this session, so those live paths cannot be claimed.
- The wider OpenJarvis suite (not `tests/nico`) still contains environment-bound
  failures unrelated to NICO (missing optional extras, network/licence checks).
  They are out of scope for this branch and were not modified.
- `tests/cli/test_preset_bind.py` requires the missing `server` extra.

## Dependency and configuration notes

- No new third-party runtime dependency was added by this session's work.
- All new behaviour is configuration-gated and default-off where it can spend,
  delete or control hardware: `desktop_input_enabled`,
  `desktop_file_delete_enabled`, `rbac_enforce`, `ups_enabled`,
  `ups_dry_run`, `briefing_enabled`.
- No API key, token, phone number or credential is hardcoded anywhere in the
  new code.
