# NICO Implementation Roadmap

Phases are sequential. A phase is only complete when its functionality is
implemented, tested, executed and documented — file existence is not evidence.

## Phase 0 — Baseline audit  ✅ complete

Deliverables: this document set, a reproducible baseline run and a failure
classification proving which failures pre-date NICO.
Evidence: `NICO_BASELINE_AUDIT.md` §4.

## Phase 1 — Foundation and NICO integration  ✅ complete

Implemented:

- `openjarvis/nico/` package (identity, profile, health, CLI).
- `nico` console script; `jarvis` retained as the compatibility alias.
- `[nico]` configuration section inside the existing `config.toml`.
- NICO persona applied only to the *default* system prompt.
- Local-first enforcement (cloud engines refused unless explicitly authorised).
- Health checks with `ok/warn/fail/skipped` semantics and a non-zero exit code.
- Startup banner and `--version`/help identity switch.
- Profile activation logged under the `openjarvis.nico` logger.

Acceptance evidence: `uv run pytest tests/nico` → 72 passed; regression parity
with the baseline suites (61 failed / 2,790 passed / 188 skipped, identical to
unmodified code).

Not done in this phase: clean-machine installation test, PyO3/desktop builds
(no Rust toolchain on this host).

## Phase 2 — Universal permission and action gateway  ✅ complete (local)

Implemented in `security/permission_gateway.py`, wired into
`ToolExecutor.execute()` and inherited process-wide:

risk classification, approval requests with TTL, single-use consumption,
confirmation codes for critical actions, standing allow/deny rules,
revocation scopes, Merkle-chained auditing, fail-closed error handling, and
CLI management (`nico permissions …`).

Adversarial coverage proves the gate cannot be bypassed through a plain
executor, a lazily created executor, the direct-operation helper, an
interactive confirmation, approval replay, cross-agent approval reuse, or a
raising gateway.

Still open for this phase (not required to gate local tool dispatch):

- remote approval transport (mobile/Telegram) — depends on Phases 10/13;
- an approval UI in the desktop/web client;
- policy files mapping organisational roles to risk thresholds.

## Phase 3 — Memory and personalisation  ✅ complete

Implemented on top of the existing `FactStore` (no second database):

- `openjarvis/nico/memory.py` — scoped `NicoMemory`: kinds
  (`fact`/`preference`/`project`/`summary`), `user:<id>` and `project:<name>`
  scopes, ranked recall (lexical + recency + kind, optional semantic scorer),
  extractive conversation summaries, correction, deletion by id/scope/all,
  export/import, hash-verified backup/restore and stats.
- `memory/store.py` — `Fact` gained optional `kind`/`scope`/`updated_at`
  metadata (legacy rows unaffected); `FactStore.add_entry/update/remove` were
  added with safe defaults and atomic implementations in `LocalFactStore`
  (cross-process locked, dedupe now scoped).
- `openjarvis/security/memory_privacy.py` — deterministic credential detector
  (API keys, GitHub/Slack/Stripe/Google/AWS tokens, private keys, JWTs,
  credentialed URLs, labelled passwords, Luhn-valid card numbers) with a
  process-wide enforcement flag.
- Enforcement wired into all three write paths: `NicoMemory`, the
  `memory_manage` agent tool and the automatic `MemoryService` extractor.
- `[nico] user_id` and `[nico] memory_privacy_enabled` config keys; the CLI
  and API now share one personal scope.
- `nico memory personal|recall|export|import|backup|restore` commands.

Acceptance evidence: 48 memory tests (`tests/nico/test_memory.py`), 122 NICO
suite tests passing, regression parity on `tests/memory tests/tools`
(41 failed / 1,208 passed / 59 skipped, identical to the untouched tree — all
41 are the missing native `openjarvis_rust` backend), and a live CLI run of
store → list → recall → export → backup → purge → restore.

Not done: embedding-backed retrieval is available only when a caller injects a
semantic scorer (the native memory backend cannot be built on this host), and
memory contents are not yet encrypted at rest (Phase 14).

## Phase 4 — Voice and audio  ⬜ next

Plan: wire `speech/` (faster-whisper STT, Kokoro TTS) to the `[nico]` voice
settings, add wake word + push-to-talk, route `text_to_speech` through the
gateway (low risk) and add an audio health check that reports the real device
list. Blocked for verification: `sounddevice`/`av` extras and physical
microphone/speaker testing on this host.

## Phase 5 — Local AI orchestration

Plan: bind the existing `orchestrator`/`native_react` agents to NICO's model
lifecycle (discovery, pull, switch, VRAM/RAM guard) and verify a multi-step
task against a real local model. Groundwork verified: Ollama 0.40.16 is
running and `qwen2.5:3b` is installed (`qwen3.5:4b` is not).

## Phase 6 — Windows desktop automation

Plan: expose `shell_exec`/file tools through constrained Windows-specific
operations, keep the gateway tier mapping (code execution = high, destructive =
critical), make screen awareness opt-in (`nico.screen_awareness`, default
false), and test both allowed and denied operations.

## Phase 7 — Browser automation and research

Plan: enable the Playwright extra, add DOM/form/download guards, keep
prompt-injection fencing on non-local tool output, and add citation-aware
research workflows.

## Phase 8 — Google productivity

Plan: use `jarvis connect gdrive` OAuth, map Gmail/Calendar/Drive/Tasks tools
to the gateway (`channel:send` = high, deletes = critical/high), test with a
dedicated account. Blocked: requires user OAuth consent.

## Phase 9 — GitHub integration

Plan: repository inspection/PR/issue tools through the gateway; destructive
operations require approval. Blocked: needs a dedicated test repository.

## Phase 10 — WhatsApp

Plan: dual-account bridge using the existing Baileys bridge, message approval
via the gateway, contact allow-lists. Blocked: dedicated accounts and platform
constraints.

## Phase 11 — Shopping and Home Assistant

Plan: new connectors (Amazon/Flipkart read-only search/cart, purchase =
critical), Home Assistant REST/WebSocket integration with device control at
medium/high risk. Not started.

## Phase 12 — Scheduler and autonomy

Plan: persist scheduled tasks, route them through the gateway, add
autonomy tiers driven by `auto_approve_max_risk`, overnight notification
filtering, and restart recovery.

## Phase 13 — Mobile applications

Plan: native iOS/Android clients over the authenticated API, with approval
inbox and voice. Blocked: mobile toolchains not available here.

## Phase 14 — Remote access, backup, reliability

Plan: Tailscale-only binding, device auth, encrypted SQLite/config backups with
a tested restore, crash recovery.

## Phase 15 — Deployment and release

Plan: Windows installer that provisions uv, Ollama, model, service and startup,
plus update/uninstall/diagnostics. Existing installer scaffolding can be
extended rather than replaced.

## Critical path

`3 → 4 → 5 → 6/7 → 8/9/10 → 11 → 12 → 13 → 14 → 15`

External dependencies that block verification (not implementation): Google
OAuth account, GitHub test repo, WhatsApp accounts, Home Assistant instance,
audio hardware, iOS/Android toolchains, Rust toolchain, Tailscale.
