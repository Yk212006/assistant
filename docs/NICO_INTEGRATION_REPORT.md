# NICO Integration Report

Date: 2026-11-19
Branch: `feature/nico-complete-remediation`

All workflows below are wired to the same engine: one `ToolExecutor`, one
permission gateway, one memory store, one scheduler and one mobile backend. No
workflow has its own duplicate business logic.

## Workflow A — Mobile conversation (PWA → same engine → WhatsApp)

| Step | Status | Evidence |
|---|---|---|
| Open PWA and authenticate | **LIVE VERIFIED** | Real server: 401 without the code, dashboard with valid code |
| Send a message, local model processes it | **LIVE VERIFIED** | `POST /v1/mobile/chat` returned `PWA OK` from `qwen2.5:3b` on this machine |
| Retrieve relevant memory | PASS | Same `NicoMemory` instance; memory tests unchanged |
| Save conversation | **LIVE VERIFIED** | `GET /v1/mobile/history` replayed the user turn and the assistant reply |
| WhatsApp sees the same backend | ACCOUNT REQUIRED | Bridge and voice-note handling implemented and tested; no linked phone |

Both interfaces share `mobile.py`/`mobile_web.py` state and the same approval
queue; there is no second database.

## Workflow B — Voice task

PASS (implemented) / **ACCOUNT REQUIRED** (live note).
`whatsapp.py` now downloads voice media, enforces a 25 MB cap, transcribes
through the local faster-whisper path only, deduplicates by message id in a
durable file, and feeds the transcript into the existing chat/task flow. The
task-creation path is the same autonomy/scheduler engine used by the CLI.

## Workflow C — Windows automation

PASS. Request → planner → gateway risk (LOW/MEDIUM/HIGH) → approval when
required → `DesktopController.launch/process/window` → verification through
`list_processes`/`windows`. Live evidence: 276 processes, 4 windows and 142
installed apps were read from this machine; clipboard write/read round-tripped.
Synthetic keystrokes were not aimed at the user's session, so that sub-path is
unit-tested only.

## Workflow D — Gmail

**ACCOUNT REQUIRED.** Search/summarise via the existing connector; new
send/draft/reply/forward/label operations exist behind HIGH risk and never send
without approval. All 36 Google tests pass offline against fake payloads. No
OAuth consent was available, so no live send and no delivery receipt.

## Workflow E — Calendar

**ACCOUNT REQUIRED.** Availability (`freebusy`), create, update and delete are
implemented with conflict-safe validation and HIGH risk. Offline tests pass;
no live calendar exists on this host.

## Workflow F — GitHub development

**ACCOUNT REQUIRED.** Branch creation, file put/commit (1 MB/file, 20 files per
commit), PR creation, review and branch deletion are implemented. The repo and
file names are validated; deletion is CRITICAL. No token or disposable
repository was authorized, so no live branch/PR was created.

## Workflow G — Smart home

**HARDWARE REQUIRED.** Device discovery/status and tiered control already
existed. Automation list/save/delete is new, with shell/restart refusal nested
through the whole action tree. No Home Assistant instance was reachable.

## Workflow H — Backup and recovery

PASS for the mechanism / **HARDWARE REQUIRED** for the external SSD.
Scheduled backups compute due time, create the encrypted archive, verify its
manifest, rotate old copies and report the destination. The pre-existing live
AES/DPAPI backup→verify→restore runs are unchanged and still pass; the schedule
tests exercise failure and rotation paths with a temporary destination.

## Workflow I — Proactive briefing

PASS (builder/schedule) / **ACCOUNT REQUIRED** (WhatsApp delivery) /
**PARTIAL** (voice delivery).
`briefing.py` uses the real `digest_collect` tool, never pads an empty hour, is
gated to 08:00–00:00 with a 50-minute minimum interval, allows critical alerts
through quiet hours, and registers `0 8-23 * * *` with the gateway-governed
scheduler. `deliver_whatsapp` refuses to send when the allow-list is empty.
Voice delivery is not claimed: no TTS delivery path was added for briefings.

## Workflow J — Remote access

PASS (TLS and tokens) / **HARDWARE REQUIRED** (Tailscale client).
The mobile server can serve HTTPS with a generated certificate; the test makes
a real HTTPS `/healthz` request. Device tokens issue, authenticate, revoke and
reject replays through the existing registry. Tailscale is not installed on this
host, so no tailnet traversal was performed.

## Cross-cutting integration checks

- New tools were added to the canonical capability map, the data-boundary
  egress sets and the five-tier risk map, so the existing boundary audits see
  them instead of silently ignoring them.
- The dashboard reads from the same live objects the CLI uses; it introduces no
  write path of its own.
- The briefing and cart-plan paths both stop before an irreversible action and
  state that fact in their returned payload.
