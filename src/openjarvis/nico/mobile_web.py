# ruff: noqa: E501 - the embedded HTML/CSS/JS is served verbatim.
"""NICO mobile web app — a dependency-free phone client for the assistant.

The desktop GUI ships as a React bundle and the API server needs the ``server``
extra (FastAPI/uvicorn). Neither is a good fit for "open this on my phone", so
this module serves a small installable web app from the Python standard
library. It has no third-party dependencies, binds to loopback by default and
answers only requests that present an enrolled device's own token.

Enrollment uses the owner's pairing code from
:class:`~openjarvis.nico.mobile.PairingStore` exactly once per device: the app
posts the code, the server verifies it and issues that device an individual
token (stored only as a digest), and the code is never accepted as an API
credential afterwards. Revoking one device leaves the other devices working.

Endpoints (all ``/v1/mobile/*`` routes other than enrollment require
``Authorization: Bearer <device-token>``):

======================  =====================================================
``GET  /``              the app (also ``/m`` and ``/m/``)
``GET  /m/app.js``      client script
``GET  /m/app.css``     client styles
``GET  /m/manifest.webmanifest``, ``/m/sw.js``, ``/m/icon.svg``  PWA assets
``GET  /healthz``       unauthenticated readiness probe
``GET  /v1/mobile/status``
``GET  /v1/mobile/conversations``
``GET  /v1/mobile/history``
``POST /v1/mobile/chat``
``POST /v1/mobile/reset``
``GET  /v1/mobile/approvals``
``POST /v1/mobile/approvals/<id>/approve``
``POST /v1/mobile/approvals/<id>/deny``
``POST /v1/mobile/pair`` enroll this device (code in, device token out)
======================  =====================================================
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from openjarvis.nico.mobile import (
    MobileNotPairedError,
    MobilePairingExpiredError,
    MobilePairingLockedError,
    NicoMobileChat,
    NicoMobileError,
    PairingStore,
)
from openjarvis.nico.tls import TlsError, is_loopback_host, resolve_config_tls
from openjarvis.security.actor import mobile_actor, use_actor

logger = logging.getLogger("openjarvis.nico.mobile.web")

#: Hard cap on a request body; the app never sends anything close to this.
MAX_BODY_BYTES = 64 * 1024

#: A device label is a human hint for `nico remote devices list`, nothing more.
_UA_LABELS: Tuple[Tuple[str, str], ...] = (
    ("ipad", "iPad"),
    ("iphone", "iPhone"),
    ("android", "Android device"),
    ("macintosh", "Mac"),
    ("windows", "Windows PC"),
    ("linux", "Linux device"),
)


def enroll_label(requested: Any = "", user_agent: Any = "") -> str:
    """Return the label stored for a newly enrolled device.

    The label is a human hint for ``nico remote devices list``; identity and
    authorisation come from the device id and its token. An unrecognised
    client gets a neutral label instead of a guess at its hardware. The
    registry validates the result, so an explicit label is not trusted here.
    """
    text = str(requested or "").strip()
    if text:
        return text[:64]
    agent = str(user_agent or "").lower()
    for needle, label in _UA_LABELS:
        if needle in agent:
            return label
    return "mobile device"


def enrollment_scope(device: Dict[str, Any]) -> str:
    """Name the deciding surface, including the device when one is known."""
    ident = str((device or {}).get("id", "") or "").strip()
    return f"mobile-web:{ident}" if ident else "mobile-web"


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

PAGE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
    "worker-src 'self'; base-uri 'none'; form-action 'none'"
)

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="NICO">
<title>NICO</title>
<link rel="manifest" href="/m/manifest.webmanifest">
<link rel="icon" href="/m/icon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/m/icon.svg">
<link rel="stylesheet" href="/m/app.css">
</head>
<body>
<header class="bar">
  <div class="brand"><span class="dot" id="dot"></span>NICO</div>
  <div class="actions">
    <button class="ghost" id="statusBtn" type="button">Status</button>
    <button class="ghost" id="approvalsBtn" type="button">Approvals<span class="badge" id="approvalBadge" hidden>0</span></button>
    <button class="ghost" id="newBtn" type="button">New</button>
  </div>
</header>
<main id="messages" aria-live="polite"></main>
<form id="composer" class="composer">
  <textarea id="input" rows="1" maxlength="4096" placeholder="Ask NICO anything" autocomplete="off"></textarea>
  <button id="sendBtn" type="submit">Send</button>
</form>

<section class="sheet" id="pairSheet" hidden>
  <div class="sheet-body">
    <h1>Enroll this device</h1>
    <p>Run <code>nico mobile pair</code> on the computer running NICO and enter the code it prints. This device gets its own token, kept only in this browser.</p>
    <input id="pairInput" inputmode="latin" autocapitalize="characters" autocomplete="one-time-code" placeholder="XXXX-XXXX-XXXX">
    <button id="pairBtn" type="button">Pair</button>
    <p class="error" id="pairError" hidden></p>
  </div>
</section>

<section class="sheet" id="approvalsSheet" hidden>
  <div class="sheet-body">
    <h1>Approvals</h1>
    <p class="muted">NICO never runs these until you decide.</p>
    <div id="approvalList"></div>
    <button class="ghost wide" id="closeApprovals" type="button">Close</button>
  </div>
</section>

<section class="sheet" id="statusSheet" hidden>
  <div class="sheet-body">
    <h1>Status</h1>
    <p class="muted" id="statusUpdated"></p>
    <div class="grid" id="statusGrid"></div>
    <button class="ghost wide" id="renewBtn" type="button">Renew this device token</button>
    <button class="ghost wide" id="forgetBtn" type="button">Disconnect this device</button>
    <button class="ghost wide" id="closeStatus" type="button">Close</button>
  </div>
</section>

<script src="/m/app.js" defer></script>
</body>
</html>
"""

_CSS = """:root {
  --bg: #0b1220;
  --panel: #131c2e;
  --line: #223049;
  --text: #e8eefc;
  --muted: #8fa0bd;
  --accent: #5b8cff;
  --user: #1f3b6e;
  --danger: #ff6b6b;
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  display: flex;
  flex-direction: column;
  min-height: 100dvh;
}
.bar {
  position: sticky; top: 0; z-index: 5;
  display: flex; align-items: center; justify-content: space-between;
  padding: max(10px, env(safe-area-inset-top)) 16px 10px;
  background: rgba(11, 18, 32, .92);
  border-bottom: 1px solid var(--line);
  backdrop-filter: blur(8px);
}
.brand { font-weight: 650; letter-spacing: .08em; display: flex; align-items: center; gap: 8px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: #3f4f6b; }
.dot.on { background: #43d17c; box-shadow: 0 0 8px #43d17c; }
.dot.off { background: var(--danger); }
.actions { display: flex; gap: 8px; }
button {
  font: inherit; border-radius: 10px; border: 1px solid var(--line);
  background: var(--accent); color: #fff; padding: 9px 14px; cursor: pointer;
}
button:disabled { opacity: .55; }
.ghost { background: transparent; color: var(--text); }
.wide { width: 100%; margin-top: 12px; }
.badge {
  display: inline-block; margin-left: 6px; min-width: 18px; padding: 0 5px;
  border-radius: 9px; background: var(--danger); color: #fff; font-size: 12px;
}
#messages {
  flex: 1; padding: 16px 14px 8px; display: flex; flex-direction: column; gap: 10px;
  overflow-y: auto;
}
.bubble {
  max-width: 86%; padding: 10px 13px; border-radius: 14px;
  white-space: pre-wrap; overflow-wrap: anywhere;
}
.bubble.user { align-self: flex-end; background: var(--user); border-bottom-right-radius: 4px; }
.bubble.nico { align-self: flex-start; background: var(--panel); border: 1px solid var(--line); border-bottom-left-radius: 4px; }
.bubble.error { align-self: flex-start; background: #331b21; border: 1px solid #5c2733; color: #ffd0d0; }
.muted { color: var(--muted); font-size: 14px; }
.composer {
  position: sticky; bottom: 0; display: flex; gap: 8px; padding: 10px 12px max(10px, env(safe-area-inset-bottom));
  background: rgba(11, 18, 32, .96); border-top: 1px solid var(--line);
}
.composer textarea {
  flex: 1; resize: none; max-height: 140px; padding: 11px 12px;
  border-radius: 12px; border: 1px solid var(--line); background: var(--panel);
  color: var(--text); font: inherit;
}
.sheet {
  position: fixed; inset: 0; z-index: 20; display: flex; align-items: flex-end;
  background: rgba(3, 7, 14, .7);
}
.sheet[hidden] { display: none; }
.sheet-body {
  width: 100%; max-height: 88dvh; overflow-y: auto;
  background: var(--panel); border-top-left-radius: 18px; border-top-right-radius: 18px;
  padding: 20px 18px max(20px, env(safe-area-inset-bottom));
}
.sheet-body h1 { font-size: 20px; margin: 0 0 8px; }
.sheet-body input {
  width: 100%; margin: 12px 0; padding: 12px; border-radius: 10px;
  border: 1px solid var(--line); background: var(--bg); color: var(--text);
  font: inherit; letter-spacing: .12em; text-transform: uppercase;
}
.error { color: #ffb3b3; }
.approval {
  border: 1px solid var(--line); border-radius: 12px; padding: 12px; margin-top: 10px;
}
.approval h2 { font-size: 15px; margin: 0 0 4px; }
.approval .row { display: flex; gap: 8px; margin-top: 10px; }
.approval .row button { flex: 1; }
.approval .deny { background: transparent; border-color: var(--danger); color: var(--danger); }
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 12px; }
.card { border: 1px solid var(--line); border-radius: 12px; padding: 10px 12px; background: var(--bg); }
.card h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin: 0 0 6px; }
.card p { margin: 0; font-size: 15px; overflow-wrap: anywhere; }
.card.full { grid-column: 1 / -1; }
"""

_JS = """(function () {
  'use strict';
  var TOKEN_KEY = 'nico.device-token';
  var LEGACY_KEY = 'nico.pairing';
  var deviceId = '';
  var deviceExpires = '';
  var CONV = 'web:main';
  var messages = document.getElementById('messages');
  var input = document.getElementById('input');
  var sendBtn = document.getElementById('sendBtn');
  var dot = document.getElementById('dot');
  var pairSheet = document.getElementById('pairSheet');
  var pairInput = document.getElementById('pairInput');
  var pairError = document.getElementById('pairError');
  var approvalsSheet = document.getElementById('approvalsSheet');
  var approvalList = document.getElementById('approvalList');
  var approvalBadge = document.getElementById('approvalBadge');
  var busy = false;

  // The device token is a bearer credential held in localStorage, so any
  // script that ever runs on this origin could read it. The page ships no
  // inline script and a strict CSP, and the token is revocable from the
  // computer with `nico remote devices revoke <id>`. It is never placed in the
  // URL, never logged and never cached by the service worker.
  function token() { return localStorage.getItem(TOKEN_KEY) || ''; }
  function setToken(value) { localStorage.setItem(TOKEN_KEY, value); }
  function forgetToken() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(LEGACY_KEY);
  }

  function deviceLabel() {
    var agent = navigator.userAgent || '';
    if (/iPad/i.test(agent)) { return 'iPad'; }
    if (/iPhone/i.test(agent)) { return 'iPhone'; }
    if (/Android/i.test(agent)) { return 'Android device'; }
    if (/Windows/i.test(agent)) { return 'Windows PC'; }
    if (/Macintosh/i.test(agent)) { return 'Mac'; }
    return 'mobile browser';
  }

  function api(path, options, retried) {
    options = options || {};
    var headers = options.headers || {};
    // Remember which credential this request actually presented: a renewal or
    // another tab can rotate it while the request is in flight.
    var presented = token();
    headers['Authorization'] = 'Bearer ' + presented;
    if (options.body) { headers['Content-Type'] = 'application/json'; }
    return fetch(path, {
      method: options.method || 'GET',
      headers: headers,
      body: options.body ? JSON.stringify(options.body) : undefined
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        // Only an authentication answer clears the stored token. A network
        // error, a 5xx or an unreadable body leaves a still-valid token alone.
        if (response.status === 401 || response.status === 403) {
          // A newer token is stored than the one this request carried, so the
          // refusal is about a superseded credential rather than this device's
          // access. Retry once with the current token instead of erasing one
          // that still works.
          if (!retried && token() && token() !== presented) {
            return api(path, options, true);
          }
          var expired = data.code === 'expired-device';
          forgetToken();
          showPairing(expired
            ? 'This device token expired. Enroll this device again with the pairing code.'
            : 'This device is no longer enrolled. Enter the pairing code.');
          throw new Error(expired ? 'expired' : 'unpaired');
        }
        if (!response.ok) { throw new Error(data.error || ('HTTP ' + response.status)); }
        return data;
      });
    });
  }

  function showPairing(reason) {
    dot.className = 'dot off';
    var status = document.getElementById('statusSheet');
    var approvals = document.getElementById('approvalsSheet');
    if (status) { status.hidden = true; }
    if (approvals) { approvals.hidden = true; }
    if (reason) {
      pairError.textContent = reason;
      pairError.hidden = false;
    }
    pairSheet.hidden = false;
  }

  function hidePairing() {
    pairSheet.hidden = true;
    pairError.hidden = true;
  }

  function addBubble(role, text) {
    var node = document.createElement('div');
    node.className = 'bubble ' + role;
    node.textContent = text;
    messages.appendChild(node);
    messages.scrollTop = messages.scrollHeight;
    return node;
  }

  function loadHistory() {
    return api('/v1/mobile/history?conversation_id=' + encodeURIComponent(CONV) + '&limit=60')
      .then(function (data) {
        messages.textContent = '';
        (data.messages || []).forEach(function (row) {
          addBubble(row.role === 'user' ? 'user' : 'nico', row.content);
        });
        if (!(data.messages || []).length) {
          addBubble('nico', 'NICO is ready. This thread keeps its context, and any action that needs approval shows up under Approvals.');
        }
        dot.className = 'dot on';
        hidePairing();
      })
      .catch(function (error) {
        if (error.message !== 'unpaired') { addBubble('error', 'Could not load history: ' + error.message); }
      });
  }

  function send(text) {
    if (busy || !text.trim()) { return; }
    busy = true;
    sendBtn.disabled = true;
    addBubble('user', text);
    var pending = addBubble('nico', '…');
    api('/v1/mobile/chat', { method: 'POST', body: { conversation_id: CONV, message: text } })
      .then(function (data) {
        pending.textContent = data.reply;
        dot.className = 'dot on';
        refreshBadge();
      })
      .catch(function (error) {
        pending.className = 'bubble error';
        pending.textContent = error.message === 'expired'
          ? 'This device token expired. Enroll this device again with the pairing code.'
          : (error.message === 'unpaired'
            ? 'Pair this device to continue.'
            : 'NICO could not answer: ' + error.message);
      })
      .finally(function () {
        busy = false;
        sendBtn.disabled = false;
        messages.scrollTop = messages.scrollHeight;
      });
  }

  function refreshBadge() {
    return api('/v1/mobile/approvals').then(function (data) {
      var count = (data.approvals || []).length;
      approvalBadge.hidden = count === 0;
      approvalBadge.textContent = String(count);
    }).catch(function () {});
  }

  function renderApprovals(items) {
    approvalList.textContent = '';
    if (!items.length) {
      var empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = 'Nothing is waiting for approval.';
      approvalList.appendChild(empty);
      return;
    }
    items.forEach(function (item) {
      var card = document.createElement('div');
      card.className = 'approval';
      var title = document.createElement('h2');
      title.textContent = item.tool + ' · ' + item.risk;
      var preview = document.createElement('p');
      preview.className = 'muted';
      preview.textContent = (item.preview || '{}').slice(0, 400);
      var row = document.createElement('div');
      row.className = 'row';
      var approve = document.createElement('button');
      approve.textContent = 'Approve';
      var deny = document.createElement('button');
      deny.className = 'deny';
      deny.textContent = 'Deny';
      function decide(verb) {
        approve.disabled = true;
        deny.disabled = true;
        var confirmation = '';
        if (verb === 'approve' && item.confirmation_required) {
          confirmation = window.prompt('This is a critical action. Enter the confirmation code shown where it was requested:') || '';
        }
        api('/v1/mobile/approvals/' + encodeURIComponent(item.id) + '/' + verb, {
          method: 'POST',
          body: { confirmation: confirmation }
        }).then(function () {
          card.remove();
          refreshBadge();
        }).catch(function (error) {
          approve.disabled = false;
          deny.disabled = false;
          window.alert(error.message);
        });
      }
      approve.addEventListener('click', function () { decide('approve'); });
      deny.addEventListener('click', function () { decide('deny'); });
      row.appendChild(approve);
      row.appendChild(deny);
      card.appendChild(title);
      card.appendChild(preview);
      if (item.confirmation_required) {
        var note = document.createElement('p');
        note.className = 'muted';
        note.textContent = 'Critical action: the confirmation code is required.';
        card.appendChild(note);
      }
      card.appendChild(row);
      approvalList.appendChild(card);
    });
  }

  function openApprovals() {
    approvalsSheet.hidden = false;
    api('/v1/mobile/approvals')
      .then(function (data) { renderApprovals(data.approvals || []); })
      .catch(function (error) { approvalList.textContent = error.message; });
  }

  function card(title, value, full) {
    var node = document.createElement('div');
    node.className = 'card' + (full ? ' full' : '');
    var heading = document.createElement('h2');
    heading.textContent = title;
    var body = document.createElement('p');
    body.textContent = value;
    node.appendChild(heading);
    node.appendChild(body);
    return node;
  }

  function openStatus() {
    var sheet = document.getElementById('statusSheet');
    var grid = document.getElementById('statusGrid');
    var updated = document.getElementById('statusUpdated');
    sheet.hidden = false;
    grid.textContent = '';
    updated.textContent = 'Loading…';
    api('/v1/mobile/dashboard').then(function (data) {
      var model = data.model || {};
      var system = data.system || {};
      var health = data.health || {};
      var approvals = data.approvals || {};
      var backups = data.backups || {};
      var scheduler = data.scheduler || {};
      var security = data.security || {};
      var whatsapp = data.whatsapp || {};
      var healthSummary = health.summary || {};
      deviceId = data.device_id || deviceId;
      grid.appendChild(card('Assistant', (data.assistant || {}).name || 'NICO'));
      deviceExpires = data.device_expires_at || deviceExpires;
      grid.appendChild(card('Device', (data.device_label || 'this device') + (data.device_id ? ' · ' + data.device_id : '')));
      grid.appendChild(card('Token', deviceExpires ? ('expires ' + deviceExpires) : 'no expiry reported'));
      grid.appendChild(card('Model', model.model || model.error || 'unknown'));
      grid.appendChild(card('Engine', (model.engine || '') + (model.loaded ? ' · loaded' : '')));
      grid.appendChild(card('Health', health.ok ? 'all checks pass' : (healthSummary.failed || 0) + ' failing'));
      grid.appendChild(card('CPU', system.cpu_percent == null ? 'n/a' : system.cpu_percent + '%'));
      grid.appendChild(card('RAM', system.ram_percent == null ? 'n/a' : system.ram_percent + '%'));
      grid.appendChild(card('Disk free', system.disk_free_gb == null ? 'n/a' : system.disk_free_gb + ' GB'));
      grid.appendChild(card('Approvals', String(approvals.pending || 0) + ' pending'));
      grid.appendChild(card('Backups', (backups.count || 0) + (backups.enabled ? ' · scheduled' : ' · manual')));
      grid.appendChild(card('Scheduler', JSON.stringify(scheduler.tasks || {})));
      grid.appendChild(card('WhatsApp', whatsapp.enabled ? ((whatsapp.accounts || []).length + ' account(s)') : 'off'));
      grid.appendChild(card('Security', security.locked_down ? 'LOCKDOWN' : (security.rbac_enforced ? 'RBAC enforced' : 'RBAC off')));
      var integrations = (data.integrations || []).map(function (item) {
        return item.id + ': ' + (item.connected ? 'connected' : 'off');
      }).join('\\n');
      grid.appendChild(card('Integrations', integrations || 'none', true));
      updated.textContent = 'Updated ' + (data.generated_at || '');
    }).catch(function (error) {
      updated.textContent = 'Could not load status: ' + error.message;
    });
  }

  document.getElementById('composer').addEventListener('submit', function (event) {
    event.preventDefault();
    var text = input.value;
    input.value = '';
    input.style.height = 'auto';
    send(text);
  });

  input.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      document.getElementById('composer').dispatchEvent(new Event('submit'));
    }
  });

  input.addEventListener('input', function () {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 140) + 'px';
  });

  document.getElementById('newBtn').addEventListener('click', function () {
    if (!window.confirm('Clear this conversation on NICO?')) { return; }
    api('/v1/mobile/reset', { method: 'POST', body: { conversation_id: CONV } })
      .then(function () {
        messages.textContent = '';
        addBubble('nico', 'Conversation cleared.');
      })
      .catch(function (error) { addBubble('error', error.message); });
  });

  document.getElementById('approvalsBtn').addEventListener('click', openApprovals);
  document.getElementById('statusBtn').addEventListener('click', openStatus);
  document.getElementById('closeStatus').addEventListener('click', function () {
    document.getElementById('statusSheet').hidden = true;
  });
  document.getElementById('closeApprovals').addEventListener('click', function () {
    approvalsSheet.hidden = true;
  });

  document.getElementById('pairBtn').addEventListener('click', function () {
    var code = pairInput.value.trim();
    if (!code) { return; }
    var pairBtn = document.getElementById('pairBtn');
    pairBtn.disabled = true;
    fetch('/v1/mobile/pair', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: code, label: deviceLabel() })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok || !data.token) {
          throw new Error(data.error || 'Enrollment failed');
        }
        // The code only proved the owner approved this enrollment. From here
        // on this device identifies itself with its own token, and the code is
        // never stored again.
        pairInput.value = '';
        forgetToken();
        setToken(data.token);
        deviceId = data.device_id || '';
        hidePairing();
        loadHistory();
      });
    }).catch(function (error) {
      pairError.textContent = error.message;
      pairError.hidden = false;
    }).finally(function () {
      pairBtn.disabled = false;
    });
  });

  document.getElementById('renewBtn').addEventListener('click', function () {
    var btn = document.getElementById('renewBtn');
    var label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Renewing…';
    fetch('/v1/mobile/renew', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token(), 'Content-Type': 'application/json' },
      body: '{}'
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (response.status === 401 || response.status === 403) {
          forgetToken();
          showPairing('This device token expired. Enroll this device again with the pairing code.');
          throw new Error('expired');
        }
        if (!response.ok || !data.token) { throw new Error(data.error || 'Renewal failed'); }
        // The stored token is replaced only after the server accepted the
        // rotation, so a failed attempt leaves this device able to connect.
        setToken(data.token);
        deviceExpires = data.expires_at || '';
        btn.textContent = 'Token renewed';
        window.setTimeout(function () { btn.textContent = label; }, 2000);
        loadHistory();
      });
    }).catch(function (error) {
      if (error.message !== 'expired') {
        btn.textContent = label;
        window.alert('Could not renew this device token: ' + error.message);
      }
    }).finally(function () { btn.disabled = false; });
  });

  document.getElementById('forgetBtn').addEventListener('click', function () {
    if (!window.confirm("Forget this device token? You will need the pairing code to enroll it again.")) { return; }
    forgetToken();
    deviceId = '';
    messages.textContent = '';
    document.getElementById('statusSheet').hidden = true;
    showPairing();
  });

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/m/sw.js', { scope: '/' }).catch(function () {});
  }

  if (token()) { loadHistory(); } else { showPairing(); }
  refreshBadge();
})();
"""

_SW = """'use strict';
const SHELL = 'nico-shell-v1';
const ASSETS = ['/', '/m/', '/m/app.css', '/m/app.js', '/m/icon.svg', '/m/manifest.webmanifest'];
self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(SHELL).then((cache) => cache.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== SHELL).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (url.pathname.startsWith('/v1/') || event.request.method !== 'GET') {
    return;  // API responses are never cached.
  }
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request).then((hit) => hit || caches.match('/')))
  );
});
"""

_MANIFEST = {
    "name": "NICO",
    "short_name": "NICO",
    "description": "Your personal AI assistant, running on your own hardware.",
    "start_url": "/m/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#0b1220",
    "theme_color": "#0b1220",
    "icons": [
        {
            "src": "/m/icon.svg",
            "sizes": "any",
            "type": "image/svg+xml",
            "purpose": "any maskable",
        }
    ],
}

_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">
<rect width="192" height="192" rx="40" fill="#0b1220"/>
<circle cx="96" cy="96" r="54" fill="none" stroke="#5b8cff" stroke-width="8"/>
<path d="M66 128V64l60 64V64" fill="none" stroke="#e8eefc" stroke-width="12"
 stroke-linecap="round" stroke-linejoin="round"/>
</svg>
"""

_ASSETS: Dict[str, Tuple[str, str]] = {
    "/m/app.css": (_CSS, "text/css; charset=utf-8"),
    "/m/app.js": (_JS, "text/javascript; charset=utf-8"),
    "/m/sw.js": (_SW, "text/javascript; charset=utf-8"),
    "/m/icon.svg": (_ICON, "image/svg+xml"),
    "/m/manifest.webmanifest": (
        json.dumps(_MANIFEST, indent=2),
        "application/manifest+json",
    ),
}

_PAGE_PATHS = {"/", "/index.html", "/m", "/m/", "/m/index.html"}


class _Handler(BaseHTTPRequestHandler):
    server_version = "NicoMobile/1.0"
    protocol_version = "HTTP/1.1"

    # -- responses ---------------------------------------------------------

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: Optional[Dict[str, str]] = None,
    ) -> None:
        headers = dict(_SECURITY_HEADERS)
        headers.update(extra or {})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _error(self, status: int, message: str, *, code: str = "error") -> None:
        self._json(
            status,
            {"error": message, "code": code},
            {"WWW-Authenticate": 'Bearer realm="nico-mobile"'}
            if status == 401
            else None,
        )

    # -- request helpers ---------------------------------------------------

    def _presented_token(self) -> str:
        header = str(self.headers.get("Authorization", "") or "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return ""

    def _check_auth(self) -> bool:
        """Accept one enrolled device's own token, and nothing else.

        The pairing code is deliberately not an accepted credential here: it
        only proves the owner approved an enrollment, and treating it as a
        shared API key is what made every device revocable together. Identity
        comes from the token's digest lookup, never from a client-supplied
        header or body field.
        """
        self._device = {}
        token = self._presented_token()
        if not token:
            self._error(
                401,
                "This device is not enrolled. Run `nico mobile pair` and enter "
                "the code in the app to enroll it.",
                code="unpaired",
            )
            return False
        devices = getattr(self.server, "devices", None)
        if devices is None:
            # Fail closed: a server without a registry cannot identify anyone.
            self._error(
                503,
                "Device enrollment is not configured on this server.",
                code="no-device-registry",
            )
            return False
        device = devices.verify(token)
        if device is not None:
            self._device = device
            return True
        # ``verify`` answers "may this request proceed", which is all the
        # ordinary routes need. The enrollment state is only inspected for the
        # refusal message, so a phone can tell "expired, enroll again" from
        # "revoked or unknown".
        state, _ = devices.inspect(token)
        if state == "expired":
            self._error(
                401,
                "This device's token has expired. Enroll this device again with "
                "the pairing code.",
                code="expired-device",
            )
            return False
        self._error(
            401,
            "That device token is unknown or has been revoked. Enroll "
            "this device again with the pairing code.",
            code="bad-device",
        )
        return False

    def _check_origin(self) -> bool:
        """Reject cross-site POSTs; the app is same-origin only."""
        origin = str(self.headers.get("Origin", "") or "").strip()
        if not origin:
            return True
        host = str(self.headers.get("Host", "") or "")
        allowed = {f"http://{host}", f"https://{host}"}
        if origin in allowed:
            return True
        self._error(403, "Cross-origin requests are refused.", code="origin")
        return False

    def _read_json(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            self._error(400, "Invalid Content-Length.")
            return None
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._error(413, "That request body is too large.")
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(400, "The request body must be JSON.")
            return None
        if not isinstance(payload, dict):
            self._error(400, "The request body must be a JSON object.")
            return None
        return payload

    # -- routing -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        if route in {"/", "/index.html", "/m", "/m/index.html"}:
            self._send(
                200,
                _PAGE.encode("utf-8"),
                "text/html; charset=utf-8",
                {"Content-Security-Policy": PAGE_CSP},
            )
            return
        asset = _ASSETS.get(parsed.path)
        if asset is not None:
            body, content_type = asset
            extra = {"Cache-Control": "public, max-age=300"}
            if parsed.path == "/m/sw.js":
                # Let one worker cover the whole origin, not just /m/.
                extra["Service-Worker-Allowed"] = "/"
            self._send(200, body.encode("utf-8"), content_type, extra)
            return
        if route == "/healthz":
            self._json(200, {"status": "ok", "service": "nico-mobile"})
            return
        if not parsed.path.startswith("/v1/mobile/"):
            self._error(404, "Not found.", code="not-found")
            return
        if not self._check_auth():
            return

        chat = self.server.chat
        query = parse_qs(parsed.query)
        try:
            if route == "/v1/mobile/status":
                devices = getattr(self.server, "devices", None)
                self._json(
                    200,
                    {
                        **chat.status(),
                        "pairing": self.server.pairing.status(),
                        "devices": devices.count() if devices is not None else 0,
                        "device_id": (getattr(self, "_device", {}) or {}).get("id", ""),
                        "device_label": (getattr(self, "_device", {}) or {}).get(
                            "label", ""
                        ),
                        "device_expires_at": (getattr(self, "_device", {}) or {}).get(
                            "expires_at", ""
                        ),
                    },
                )
                return
            if route == "/v1/mobile/conversations":
                self._json(200, {"conversations": chat.conversations()})
                return
            if route == "/v1/mobile/history":
                conversation_id = (query.get("conversation_id") or ["web:main"])[0]
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
                self._json(
                    200,
                    {
                        "conversation_id": conversation_id,
                        "messages": chat.history(conversation_id, limit=limit),
                    },
                )
                return
            if route == "/v1/mobile/approvals":
                self._json(200, {"approvals": chat.pending_approvals()})
                return
            if route == "/v1/mobile/dashboard":
                from openjarvis.nico.dashboard import snapshot

                # The generic snapshot knows nothing about the caller; the
                # authenticated mobile route adds which device asked, which is
                # what the app's Status sheet shows.
                device = getattr(self, "_device", {}) or {}
                self._json(
                    200,
                    {
                        **snapshot(getattr(chat, "config", None)),
                        "device_id": device.get("id", ""),
                        "device_label": device.get("label", ""),
                        "device_expires_at": device.get("expires_at", ""),
                    },
                )
                return
            self._error(404, "Not found.", code="not-found")
        except NicoMobileError as exc:
            self._error(400, str(exc), code="invalid")
        except Exception as exc:  # noqa: BLE001 - reported, never a 500 traceback
            logger.exception("Mobile GET failed")
            self._error(500, f"{type(exc).__name__}: {exc}", code="internal")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        # Read the body before refusing a foreign origin: leaving bytes unread
        # on a keep-alive connection makes the client see a reset instead of
        # the 403. The size cap still applies to every request.
        payload = self._read_json()
        if payload is None:
            return
        if not self._check_origin():
            return

        if route == "/v1/mobile/pair":
            self._enroll(payload)
            return
        if route == "/v1/mobile/renew":
            # Authenticated like every other data route: only a live device
            # token gets as far as the rotation.
            if not self._check_auth():
                return
            self._renew()
            return
        if not parsed.path.startswith("/v1/mobile/"):
            self._error(404, "Not found.", code="not-found")
            return
        if not self._check_auth():
            return

        # From here on this request acts as the device whose token was just
        # verified. Nothing in the body or a header can name another device, and
        # the context is reset before the thread handles another request.
        try:
            actor = mobile_actor(getattr(self, "_device", {}) or {})
        except ValueError:
            self._error(
                401,
                "This device is not enrolled. Enroll it with the pairing code.",
                code="bad-device",
            )
            return

        chat = self.server.chat
        try:
            with use_actor(actor):
                if route == "/v1/mobile/chat":
                    reply = chat.respond(
                        payload.get("conversation_id") or "web:main",
                        payload.get("message", ""),
                        source="web",
                    )
                    self._json(200, reply.to_dict())
                    return
                if route == "/v1/mobile/reset":
                    removed = chat.reset(payload.get("conversation_id") or "web:main")
                    self._json(200, {"status": "cleared", "removed": removed})
                    return
                approval = self._approval_route(parsed.path)
                if approval is not None:
                    approval_id, approve = approval
                    result = chat.decide_approval(
                        approval_id,
                        approve=approve,
                        confirmation=str(payload.get("confirmation", "") or ""),
                        decided_by=enrollment_scope(getattr(self, "_device", {})),
                    )
                    self._json(200, result)
                    return
                self._error(404, "Not found.", code="not-found")
        except NicoMobileError as exc:
            self._error(400, str(exc), code="invalid")
        except Exception as exc:  # noqa: BLE001 - reported, never a 500 traceback
            logger.exception("Mobile POST failed")
            self._error(500, f"{type(exc).__name__}: {exc}", code="internal")

    @staticmethod
    def _approval_route(path: str) -> Optional[Tuple[str, bool]]:
        prefix = "/v1/mobile/approvals/"
        if not path.startswith(prefix):
            return None
        parts = path[len(prefix) :].strip("/").split("/")
        if len(parts) != 2 or parts[1] not in {"approve", "deny"}:
            return None
        return parts[0], parts[1] == "approve"

    def _enroll(self, payload: Dict[str, Any]) -> None:
        """Trade the owner's pairing code for this device's own token.

        The code is verified against its stored digest (with the existing
        lockout), then discarded: it is never echoed back and never becomes a
        credential. Each call creates a distinct device identity, so two
        phones enrolled from the same code can be revoked separately.
        """
        code = str(payload.get("code", "") or "")
        try:
            valid = self.server.pairing.verify(code)
        except MobilePairingLockedError as exc:
            self._error(429, str(exc), code="locked")
            return
        except MobilePairingExpiredError as exc:
            self._error(401, str(exc), code="expired-code")
            return
        except MobileNotPairedError as exc:
            self._error(401, str(exc), code="unpaired")
            return
        except NicoMobileError as exc:
            self._error(400, str(exc), code="invalid")
            return
        if not valid:
            self._error(401, "That pairing code is not valid.", code="bad-code")
            return

        devices = getattr(self.server, "devices", None)
        if devices is None:
            self._error(
                503,
                "Device enrollment is not configured on this server.",
                code="no-device-registry",
            )
            return

        from openjarvis.nico.remote import NicoRemoteError

        label = enroll_label(payload.get("label"), self.headers.get("User-Agent"))
        try:
            issued = devices.issue(label)
        except NicoRemoteError as exc:
            self._error(400, str(exc), code="invalid-label")
            return
        except Exception:  # noqa: BLE001 - a device never sees a traceback
            logger.exception("Device enrollment failed")
            self._error(500, "The device could not be enrolled.", code="internal")
            return

        logger.info("Enrolled device %s (%s)", issued["id"], issued["label"])
        self._record_device_event("device_enrolled", "enrolled", issued)
        self._json(
            200,
            {
                "status": "paired",
                "device_id": issued["id"],
                "label": issued["label"],
                "token": issued["token"],
                "created_at": issued["created_at"],
                "expires_at": issued["expires_at"],
            },
        )

    def _renew(self) -> None:
        """Rotate this device's token; its identity and creation stay put.

        Only the authenticated id is used, so a request cannot name another
        device, and the previous token stops working as soon as the update
        commits. A refusal leaves the working credential in place.
        """
        devices = getattr(self.server, "devices", None)
        if devices is None:
            self._error(
                503,
                "Device enrollment is not configured on this server.",
                code="no-device-registry",
            )
            return

        from openjarvis.nico.remote import NicoRemoteError

        try:
            renewed = devices.renew(
                (getattr(self, "_device", {}) or {}).get("id", ""),
                self._presented_token(),
            )
        except NicoRemoteError as exc:
            self._error(400, str(exc), code="renew-failed")
            return

        logger.info("Renewed the token for device %s", renewed["id"])
        self._record_device_event("device_renewed", "renewed", renewed)
        self._json(
            200,
            {
                "status": "renewed",
                "device_id": renewed["id"],
                "label": renewed["label"],
                "token": renewed["token"],
                "created_at": renewed["created_at"],
                "expires_at": renewed["expires_at"],
            },
        )

    def _record_device_event(
        self, event_type: str, action: str, device: Dict[str, Any]
    ) -> None:
        """Record an enrollment or rotation in the security audit log.

        The record names the device and the surface; it carries no token, no
        digest and no pairing code. Auditing must not undo the action it
        records, so a failure is logged here and never raised to the phone.
        """
        config = getattr(getattr(self.server, "chat", None), "config", None)
        if config is None:
            return
        try:
            from openjarvis.nico.maintenance import audit_database_path
            from openjarvis.security.audit import AuditLogger
            from openjarvis.security.types import SecurityEvent, SecurityEventType

            actor = mobile_actor(device)
            ident = str((device or {}).get("id", "") or "")
            label = str((device or {}).get("label", "") or "")
            audit = AuditLogger(db_path=audit_database_path(config))
            try:
                audit.log(
                    SecurityEvent(
                        event_type=SecurityEventType(event_type),
                        timestamp=time.time(),
                        findings=[],
                        content_preview=f"device {ident} {label}".strip()[:512],
                        action_taken=action,
                        **actor.audit_fields(),
                    )
                )
            finally:
                audit.close()
        except Exception:  # noqa: BLE001 - auditing is reported, never fatal
            logger.warning(
                "Could not record %s in the audit log", event_type, exc_info=True
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("mobile %s - %s", self.address_string(), fmt % args)


class MobileHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server carrying the chat service and pairing store."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: Tuple[str, int],
        chat: NicoMobileChat,
        pairing: Optional[PairingStore] = None,
        devices: Any = None,
        tls: Any = None,
    ) -> None:
        self.chat = chat
        self.pairing = pairing or PairingStore(config=getattr(chat, "config", None))
        self.devices = devices
        self._tls = tls
        super().__init__(address, _Handler)
        if self._tls is not None:
            # Wrap after the socket is bound and listening; every accepted
            # connection then goes through authenticated TLS.
            self.socket = self._tls.wrap_socket(self.socket, server_side=True)

    @property
    def origin(self) -> str:
        host, port = self.server_address[:2]
        if str(host) in {"0.0.0.0", "::", ""}:
            host = "127.0.0.1"
        scheme = "https" if self._tls is not None else "http"
        return f"{scheme}://{host}:{port}"


def create_mobile_server(
    chat: NicoMobileChat,
    pairing: Optional[PairingStore] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    devices: Any = None,
    allow_insecure_plaintext: bool = False,
) -> MobileHTTPServer:
    """Create (but do not start) the mobile app server.

    Every request beyond loopback presents that device's own token in an
    ``Authorization`` header, so a network listener requires server TLS. Plain
    HTTP on a non-loopback host is refused unless *allow_insecure_plaintext*
    explicitly accepts putting those tokens on the wire; loopback keeps working
    without a certificate.
    """
    tls = resolve_config_tls(getattr(chat, "config", None))
    if tls is None and not is_loopback_host(host) and not allow_insecure_plaintext:
        raise TlsError(
            f"Refusing plain HTTP on {host}: device tokens would travel in "
            "clear text. Set nico.tls_cert_file and nico.tls_key_file for "
            "HTTPS, or pass allow_insecure_plaintext=True on a trusted link."
        )
    return MobileHTTPServer((host, port), chat, pairing, devices, tls)


def serve_forever(
    server: MobileHTTPServer,
    *,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """Serve until *stop_event* is set (or the caller raises)."""
    if stop_event is None:
        server.serve_forever()
        return
    while not stop_event.is_set():
        server.handle_request()


__all__ = [
    "MAX_BODY_BYTES",
    "MobileHTTPServer",
    "PAGE_CSP",
    "create_mobile_server",
    "enroll_label",
    "enrollment_scope",
    "is_loopback_host",
    "serve_forever",
]
