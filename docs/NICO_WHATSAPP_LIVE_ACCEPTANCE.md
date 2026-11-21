# NICO WhatsApp — live acceptance procedure

This procedure is the **manual** step that no automated test in this repository
performs. Every automated WhatsApp test uses a fake bridge process: no real
account, no QR scan, no message and no network. What follows must be run by a
person, with a **dedicated assistant WhatsApp account**, and only with explicit
approval.

Do not use the operator's personal number. Do not paste credentials, QR payloads
or session files into a chat, an issue or a log.

## 0. Prerequisites

- Node.js 22+ on `PATH` (`node --version`).
- `nico.whatsapp_enabled = true`.
- Two accounts configured, each with its own `auth_dir`:

  ```toml
  [[nico.whatsapp_accounts]]
  id = "personal"
  auth_dir = "C:/Users/<you>/.openjarvis/whatsapp/personal"
  role = "user"

  [[nico.whatsapp_accounts]]
  id = "nico"
  auth_dir = "C:/Users/<you>/.openjarvis/whatsapp/nico"
  role = "assistant"
  ```

- `nico.whatsapp_allowlist` contains **only** the test recipient.
- Decide the delivery policy before starting:
  - `auto_approve_max_risk` at `high` (or above) pre-authorizes scheduled sends;
  - otherwise every scheduled notification waits in `pending_approval` until
    `nico permissions approve <id>`.

## 1. Account authentication

1. `jarvis whatsapp status` — expect `not connected` and `session: missing`.
2. Start a session for the assistant account with a send through it, or start
   the bridge; scan the QR code printed on stderr.
3. `jarvis whatsapp status` — expect `connected`.
4. Confirm the QR payload is gone: `jarvis whatsapp status --json` must not
   contain a QR string, and `qr_pending` must be `false`.

Record the exact commands and their output. A QR code is a credential: do not
keep it.

## 2. Connection verification

```powershell
jarvis whatsapp status --json
```

Expect: `session: "connected"`, `process: "running"`, `bridge_owner.owned: true`,
and no phone number, JID or message text anywhere in the payload.

Start `jarvis serve` in a second terminal and confirm:

- the auth directory lock is held by the serve process (`bridge_owner.pid`);
- a second `jarvis whatsapp send` from another shell is **refused** rather than
  starting a competing bridge;
- `jarvis health --json` reports the serving process's session.

## 3. One harmless test message

Send to the **test recipient only** (a number you control):

```powershell
jarvis whatsapp send <recipient> "NICO acceptance test 1" --account nico
```

Expect: `whatsapp.send: sent`. Confirm on the receiving phone that exactly one
message arrived. `sent` means the bridge acknowledged the send; it is **not** a
delivery receipt, and `jarvis health --json` must not claim `delivered`.

## 4. Acknowledgement verification

1. In `jarvis health --json`, confirm the notification row (if any) shows
   `ack_at` set and `delivered_at` null.
2. Confirm the provider message id is stored when Baileys returned one.
3. Confirm no duplicate message arrived.

## 5. Negative acknowledgement

Disable the account's network (airplane mode on the phone hosting the session,
or stop the bridge process) and send again:

```powershell
jarvis whatsapp send <recipient> "NICO acceptance test 2" --account nico
```

Expect a clear failure (`send_nack`, code `not-connected` or `transient`) and
**no** message on the recipient. The channel must not claim success.

## 6. Disconnect and reconnect

1. `jarvis whatsapp status` → note the connection.
2. Let the bridge drop its socket (temporarily block network, then restore it).
3. Within a minute `jarvis whatsapp status` must report the bridge's own recovery
   (`connected` again) or an accurate `bridge-error` with `process: running`.
4. No second Node process must appear (`tasklist | findstr node` — exactly one
   bridge pid).

## 7. Logout and expired session

1. From the phone: *Linked devices* → log out the NICO session.
2. Within a minute `jarvis whatsapp status` must report `auth-invalid`.
3. A send must fail closed with the re-link advice, never a silent retry.
4. Restart the bridge: it must **not** report connected until a new QR scan.

## 8. Bridge crash and recovery

1. Kill the bridge process (`taskkill /PID <bridge pid>`).
2. `jarvis whatsapp status` must report `disconnected` with `process: exited`.
3. `jarvis health` must say the process exited, not advise installing Node.js.
4. Send again: exactly one new bridge process starts, and it reuses the stored
   login without a new QR scan.

## 9. Duplicate send and uncertain outcome

1. Send the same logical notification twice with the same client id — the second
   must be answered from the recorded result, not delivered again (while the
   bridge process lives).
2. Simulate a lost acknowledgement: send while the bridge's stdout is
   unreadable (or kill the bridge immediately after the send). The outcome must
   be recorded as `uncertain`, the row kept, and **no automatic retry** may
   occur. Confirm it is visible in `jarvis health --json` (`queue.uncertain`).
3. The explicit operator retry for an uncertain row is the scheduler's
   `flush()` (the serving process runs it; there is no separate CLI command),
   and it reuses the same client id.

## 10. Account-role isolation

1. Configure **only** a `role = "user"` account and try a scheduled
   notification. Expect `Unavailable: No WhatsApp account is configured with
   role='assistant'` and no message.
2. Name the personal account explicitly as `nico.whatsapp_notify_account`.
   Expect a refusal, not a fallback.
3. Confirm nothing was sent from the personal number.

## 11. Sign-off checklist

- [ ] Assistant account authenticated, QR payload cleared afterwards
- [ ] Exactly one bridge process while `jarvis serve` owns the auth directory
- [ ] A second process is refused, not silently started
- [ ] One test message acknowledged and received once
- [ ] Negative acknowledgement reported and nothing delivered
- [ ] Reconnect and bridge restart reuse the stored login
- [ ] Logout reported as `auth-invalid`; no false connected
- [ ] Uncertain outcome held, not retried automatically
- [ ] Personal account never used for automated notifications
- [ ] No credential, QR payload, phone number or JID appeared in any log or JSON

Record the date, the assistant account id, the recipient (masked) and the
observed states. Keep the record with the release notes, not with credentials.
