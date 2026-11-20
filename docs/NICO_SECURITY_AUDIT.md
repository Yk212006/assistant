# NICO Security Audit

Date: 2026-11-19
Scope: every security-relevant change on `feature/nico-complete-remediation`
Method: code review of the diff, the existing adversarial suites, and live checks
on this Windows host. No third-party penetration test was performed.

## 1. Authorization model

- One gateway remains the only authorization path: `security/permission_gateway.py`.
  No new tool executes outside `ToolExecutor`/gateway dispatch.
- Risk tiers are explicit for every new tool. Medium, high and critical actions
  set `requires_confirmation=True` in the tool spec itself, so a missing gateway
  entry still fails closed rather than silently running.
- New critical tier entries: `github_delete_branch`,
  `home_assistant_delete_automation`, desktop delete/move-class operations.
- RBAC is enforced inside `PermissionGateway._authorize` **before** approval is
  requested. The gateway resolves the subject from an explicit argument, then
  `agent_id`, then a context variable, so a caller cannot claim a role by
  omitting an identity.
- RBAC is opt-in (`nico.rbac_enforce=false`) so existing installations and the
  651-test baseline keep their behaviour. When it is enabled, an unknown or
  unassigned subject is denied.
- Roles are ranked (read-only 20 → owner 100). A role cannot grant a risk tier
  above its `max_risk`; permission globs are allow/deny patterns, and deny wins.
- Emergency lockdown, per-role revocation and per-subject restore are persisted
  in `~/.openjarvis/nico_rbac.json` and audited. Live check: `nico roles list`
  read that real policy file.

## 2. Destructive and spend-capable surfaces

| Surface | Control |
|---|---|
| File delete | `desktop_file_delete_enabled` default false; explicit `confirm=True`; CRITICAL risk; allowed-roots containment |
| File copy/move/rename | allowed-roots containment, path traversal refusal, no overwrite of directories |
| Process stop | requires name or pid, refuses protected system processes, HIGH risk |
| Branch delete | CRITICAL, branch-name validation, default branch refused by name rules |
| Automation delete | CRITICAL, id whitelist `[A-Za-z0-9_-]{1,64}` |
| Email send | HIGH; never auto-sends a generated draft; gateway approval first |
| Marketplace purchase | no purchase tool exists; cart plan sets `orders_placed: false` and `requires_user_approval: true` |
| UPS shutdown | only runs when `nico.ups_shutdown_command` is configured; `ups_dry_run=true` default; SQLite checkpoint written first |
| Browser download | denied unless a tool sets `allow_downloads=True` for one save; directory confined to `browser_download_dir` |
| Browser upload | fail closed: an empty `browser_upload_domains` denies every upload |

## 3. Prompt-injection and untrusted content

- Existing injection fencing and external-content markers are preserved for all
  Google, GitHub, Home Assistant and shopping outputs; the new tools reuse
  `document_to_dict` and the same external-content wrapper.
- Home Assistant automations refuse `shell_command.*`, `python_script.*`,
  `hassio.*`, `homeassistant.restart` and `homeassistant.stop` anywhere in the
  action tree, including nested `if/then` blocks. Tests cover both shapes.
- WhatsApp inbound text is still treated as data; the existing bridge never
  turns a forwarded instruction into a direct tool call without gateway
  evaluation.

## 4. Credentials and secrets

- No key, token, phone number, PIN or certificate private key is hardcoded in
  source or tests. Tests use obviously fake values (`B0TEST`, `org/repo`).
- The TLS module writes its private key with owner-only permissions where the
  platform supports it, and the key is never printed by `nico remote tls show`.
- Provider repair backs the configuration up, writes only engine/host/model
  keys, and never applies without `--apply`.
- RBAC stores role assignments and digests only; the mobile pairing code and
  device tokens follow the pre-existing digest scheme.
- NICO's own notifications never run from the operator's personal WhatsApp
  account: only an enabled `role="assistant"` account may send, an explicit
  account selection cannot override that, and a credentials file is reported
  as `unverified` rather than as an authenticated session.

## 5. Transport

- `MobileHTTPServer` wraps the existing mobile server with TLS 1.2+ and an
  explicit certificate/context; the PWA origin switches to `https`.
- The TLS test performs a real HTTPS request to `/healthz` over the generated
  certificate, not a mocked socket.
- Tailscale remains a network control, not an authentication control: device
  tokens are still required. The certificate strategy is self-signed, so client
  trust must be established deliberately (install the CA/cert or pin it). This
  is documented in the acceptance report as a residual usability/security
  trade-off, not hidden.

## 6. Adversarial coverage verified in this session

- Gateway approval replay, expiry, wrong-argument reuse: existing
  `test_gateway.py` / `test_gateway_bypass.py` still pass.
- RBAC escalation attempts, unknown roles, revoked subjects, lockdown:
  `test_rbac.py` (14 tests).
- Path traversal in desktop file operations, GitHub paths/branches, HA
  automation ids, shopping item ids: explicit negative tests.
- Download/upload bypass attempts with empty allow-lists and outside-directory
  paths: `test_browser_transfers.py` plus the guard suite (27 tests).
- Provider downgrade attempts (cloud engine while `local_only=true`):
  `test_provider.py`.

## 7. Residual risks (not hidden)

1. RBAC defaults to off for compatibility. An operator who wants enforcement
   must set `nico.rbac_enforce=true`; the default is documented but is a real
   gap versus "secure by default".
2. Self-signed TLS requires manual trust on the phone. Without that, users may
   be tempted to click through warnings, which weakens transport security.
3. Desktop automation runs in the user's interactive session. Any process in
   that session can inject input; NICO cannot defend against a compromised
   desktop.
4. No independent code-execution sandbox was added for GitHub file commits:
   NICO writes source, it does not run it. CI execution remains the repository's
   responsibility.
5. No fuzzing or third-party penetration test was run; findings are limited to
   the reviewed diff and the listed tests.
6. Live account compromise scenarios (revoked Google token mid-flight,
   WhatsApp session hijack) could not be exercised without accounts.
