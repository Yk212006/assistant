# NICO Feature Matrix

Status legend: **Done** = implemented, tested and verified on this machine.
**Partial** = implemented and unit/integration tested, but a required
verification (hardware, external account, platform build) has not happened.
**Foundation only** = reusable OpenJarvis code exists but is not yet
NICO-integrated or NICO-tested. **Not started** = no NICO work exists.

| # | Phase | Status | Evidence / blocker |
|---|---|---|---|
| 0 | Baseline audit | **Done** | `NICO_BASELINE_AUDIT.md`; unmodified-tree run: 61 failed / 2,790 passed / 188 skipped |
| 1 | Foundation & NICO integration | **Done** | `nico` entry point, `[nico]` profile, persona, health checks, local-first enforcement; 72 NICO tests pass; regressions: 0 |
| 2 | Universal permission gateway | **Done** (local surface) | Risk tiers, approvals, TTL, single use, revocation, audit, fail-closed; 33 gateway tests incl. 12 adversarial bypass tests |
| 3 | Memory & personalisation | Foundation only | `memory/`, `sessions/`, `tools/storage`, `memory_manage` exist and pass their baseline tests; no NICO memory policy (credential exclusion, export/backup UX) yet |
| 4 | Voice & audio | Foundation only | `speech/` (faster-whisper, Kokoro), `tools/text_to_speech.py`, `audio_tool.py` exist; no microphone/speaker hardware test possible here (`sounddevice` not installed) |
| 5 | Local AI orchestration | Foundation only | 8 built-in agents, `orchestrator`, `native_react`, adaptive model helpers exist; no NICO-specific model lifecycle/VRAM guard verified |
| 6 | Windows automation | Foundation only | `shell_exec`, `sandbox/`, `subprocess_sandbox` exist; gateway classifies them, but no real desktop-control workflow has been validated |
| 7 | Browser automation & research | Foundation only | `tools/browser.py` (Playwright), `web_search`, injection scanner exist; Playwright browsers not installed, no workflow test |
| 8 | Google productivity | Foundation only | `connectors/`, `channel-gmail` extra, `jarvis connect gdrive` exist; OAuth needs a user account — not tested |
| 9 | GitHub integration | Foundation only | `tools/git_tool.py`, GitHub-facing skills/CLI exist; no dedicated-repository test run |
| 10 | WhatsApp | Foundation only | `channels/whatsapp_baileys_bridge` exists; dual-account architecture not built or tested |
| 11 | Shopping & Home Assistant | Not started | No Amazon/Flipkart or Home Assistant integration in the foundation |
| 12 | Scheduler & autonomy | Foundation only | `scheduler/`, `daemon/`, `proactive` + `ApprovalStore` exist; NICO autonomy tiers not wired to the new gateway |
| 13 | Mobile apps (iOS/Android) | Not started | No native client; Tauri desktop shell exists but cannot build here (no Rust) |
| 14 | Remote access, backup, reliability | Not started | No Tailscale integration, encrypted backup or restore test |
| 15 | Deployment & installer | Partial | Existing `scripts/install`, `deploy/`, systemd/Windows service scaffolding; NICO-branded installer not built |

## Verified NICO capabilities

| Capability | Test |
|---|---|
| `nico` command exists and shares all OpenJarvis subcommands | `test_health_cli.py`, manual `uv run nico --help` |
| `jarvis` compatibility alias unchanged | full baseline suites re-run: 0 regressions |
| NICO identity and persona | `test_identity.py` (12 tests) |
| `[nico]` config section parsed from the same `config.toml` | `test_config.py` (8 tests) |
| Local-only enforcement refuses cloud engines | `test_config.py`, `test_identity.py`, `test_health_cli.py` |
| Health checks distinguish ok / warn / fail / skipped | `test_health_cli.py` |
| Risk classification (5 tiers + escalation) | `test_gateway.py` (8 tests) |
| Approval required for medium/high/critical | `test_gateway.py` (11 tests) |
| Critical requires confirmation code | `test_gateway.py` |
| Approval is single-use and bound to tool+agent+arguments | `test_gateway.py`, `test_gateway_bypass.py` |
| Expiry and "silence is not approval" | `test_gateway.py` |
| Revocation scopes | `test_gateway.py` |
| Every dispatch path is gated (executor, lazy executor, direct-op helper) | `test_gateway_bypass.py` (7 tests) |
| Interactive "yes" cannot approve critical actions | `test_gateway_bypass.py` |
| Gateway failure denies execution | `test_gateway.py`, `test_gateway_bypass.py` |
| Audit chain validity for gateway decisions | `test_gateway.py` |
| `nico permissions` approve/pending CLI flow | `test_health_cli.py` |

## Not claimed

No phase beyond 2 is NICO-complete. Nothing in the matrix above is marked
"Done" on the strength of a file existing: every Done row has an executed test
or an executed command behind it. Hardware, external-account and mobile rows
remain external acceptance dependencies.
