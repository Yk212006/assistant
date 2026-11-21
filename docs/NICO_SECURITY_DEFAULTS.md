# NICO Security Defaults

Date: 2026-11-21
Scope: `security.*`, `security.capabilities.*` and `nico.*` settings that decide
what may run without an approval.

This document **describes** the shipped defaults and recommends a pilot
configuration. It does **not** change them: security policy belongs to the
owner, and no profile is applied silently.

## Shipped defaults (measured from `core/config.py`)

| Setting | Default | What it actually does | Risk if left as-is |
|---|---|---|---|
| `security.profile` | `""` (unset) | No preset is applied. The gateway is still installed and every tool keeps its risk tier, but RBAC role ceilings and capability deny-by-default are not switched on by a profile. | A capable local account can invoke medium-risk tools without role checks. Approvals still apply above `auto_approve_max_risk`. |
| `security.capabilities.enabled` | `False` | Capability declarations are not enforced; the risk tier and approval boundary still are. | Tools whose declared capabilities would forbid an action are not blocked by capability, only by tier. |
| `security.capabilities.default_deny` | `False` | A tool with no matching capability rule is allowed (subject to risk tier) rather than denied. | New/unknown tools do not fail the capability check closed. |
| `nico.rbac_enforce` | `False` | Role ceilings are not applied. `supervised`/`restricted` profiles turn this on. | No per-role least privilege until roles exist and enforcement is on. |
| `nico.auto_approve_max_risk` | `"low"` | Read-only and low actions run unaided; medium, high and critical require an approval; critical also needs the confirmation code. | Medium actions (screen capture, Gmail archive, GitHub comment) still prompt — the safe side of this setting. |
| `nico.gateway_enabled` | `True` | Installs the permission gateway; `supervised`/`restricted` refuse to start without it. | Disabling it removes the approval boundary entirely; the profile validators reject that combination. |
| `security.fail_closed` | `True` | A mandatory security component that cannot initialise is a startup error, not a warning. | Keep on. |
| `security.audit_retention_days` | `0` | Keep every audit row. Scheduled pruning does nothing; `audit prune` requires an explicit window. | Audit database grows without bound (disk, backup size). |
| `security.audit_log_path` | `~/.openjarvis/audit.db` | Approval decisions and tool executions are chained here. | Empty path makes `supervised`/`restricted` a configuration error. |
| `nico.local_only` | `True` | Cloud engines are refused; no silent fallback. | Turning it off authorises cloud inference explicitly. |
| `security.allowed_dirs` | `[]` | File tools are unrestricted unless directories are listed. | Set it to constrain file access to project/data folders. |

## Preset profiles

`known_security_profiles()` accepts `development`, `personal`, `shared`,
`supervised`, `restricted`, `server` (presets live in `core/config.py`).

| Profile | Capabilities | RBAC | Audit retention | Notable |
|---|---|---|---|---|
| `personal` | default (off) | off | keep all | Local single-user convenience |
| `supervised` | enabled + deny by default | enforced | keep all | Recommended pilot profile |
| `restricted` | enabled + deny by default | enforced | 180 days | Blocks instead of redacting, disables desktop input, file delete, mobile |
| `server` | enabled + deny by default | not implied | keep all | Binds `0.0.0.0`; only for a reviewed deployment |
| `shared` | enabled + deny by default | not implied | keep all | Multi-user machine |
| `development` | default | off | keep all | Explicit opt-out of role ceilings for local development |

`supervised` and `restricted` also **require** the permission gateway and a
non-empty `security.audit_log_path`, and fail startup otherwise.

## Recommended pilot configuration

Single-user Windows machine, local model, no public exposure:

```toml
[security]
profile = "supervised"
audit_retention_days = 180
allowed_dirs = ["C:/Users/yatin/Pictures/OpenJarvis-main", "C:/Users/yatin/.openjarvis"]

[security.capabilities]
enabled = true
default_deny = true

[nico]
local_only = true
gateway_enabled = true
rbac_enforce = true
auto_approve_max_risk = "read-only"
```

### Important ordering caveat

`rbac_enforce = true` applies role ceilings **before** any role exists. Assign
roles first, then enable enforcement, or ordinary tools will be denied:

```
nico roles assign local-user admin      # inspect with `nico roles list`
```

If roles are not yet assigned, run with `profile = "supervised"` only until they
are; do not leave RBAC on with an unmapped user.

## Not recommended

- `security.profile = "server"` on a laptop: it binds all interfaces.
- `nico.gateway_enabled = false` with `supervised`/`restricted`: refused at startup by design.
- `auto_approve_max_risk = "high"` or `"critical"`: removes the approval step for consequential actions.
- `audit_retention_days` below 30 for security-relevant records; pruning archives first but a very short window removes evidence quickly.

## What was and was not changed

No default was modified in this pass. The only code change in this area is
scheduled pruning, which remains a no-op while `audit_retention_days = 0`.
