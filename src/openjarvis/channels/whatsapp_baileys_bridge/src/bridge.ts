/**
 * OpenJarvis WhatsApp Baileys Bridge
 *
 * JSON-line protocol on stdio. Every command that has an outcome carries a
 * unique correlation id and the bridge answers with that id, so a caller can
 * never attribute a result to the wrong request.
 *
 * Input commands (stdin):
 *   {"type":"send","client_id":"<id>","jid":"<jid>","text":"<message>"}
 *   {"type":"status","request_id":"<id>"}
 *   {"type":"disconnect"}
 *
 * Output events (stdout):
 *   {"type":"send_ack","client_id":"<id>","message_id":"<provider id>"}
 *   {"type":"send_nack","client_id":"<id>","code":"<class>","message":"<safe text>"}
 *   {"type":"status_result","request_id":"<id>","state":"connected"|"connecting"|"disconnected"|"error","logged_out":bool}
 *   {"type":"message","jid":"<jid>","sender":"<sender>","text":"<text>","message_id":"<id>"}
 *   {"type":"status","status":"connected"|"disconnected"}
 *   {"type":"qr","data":"<qr-string>"}
 *   {"type":"error","message":"<description>"}
 *
 * Guarantees
 * ----------
 * * A send is never dropped silently: with no usable socket the bridge answers
 *   with an explicit ``send_nack``.
 * * ``send_ack`` is emitted only after Baileys' ``sendMessage`` resolved, and
 *   carries the provider message id when Baileys returned one.
 * * Only successful acknowledgements are remembered, in a bounded cache of the
 *   500 most recent ids. A repeated ``client_id`` is answered from that cache
 *   instead of being sent twice, so an ambiguous retry cannot duplicate a
 *   message while this process lives. A negative acknowledgement is never
 *   remembered: a key that failed is free to attempt delivery again. An id
 *   older than the last 500 acknowledgements is evicted and could be sent
 *   again. The cache is process-local and lost on restart; exactly-once
 *   delivery is not guaranteed.
 * * ``status_result`` reports the real socket state. ``connected`` requires an
 *   authenticated socket (``sock.user.id``), never merely a running process.
 * * Error text is sanitized before it leaves the bridge: no phone numbers, no
 *   JIDs, no credentials.
 */

import makeWASocket, {
  DisconnectReason,
  useMultiFileAuthState,
  WASocket,
} from "@whiskeysockets/baileys";
import * as readline from "readline";
import pino from "pino";
import * as qrcodeTerminal from "qrcode-terminal";

import { isParseFailure, parseCommandLine } from "./protocol_input";
import { SendRegistry, SendReply } from "./send_registry";

// Baileys' default logger writes JSON log lines to stdout, which would corrupt
// the JSON-line protocol below. Keep its logs off stdout entirely.
const silentLogger = pino({ level: "silent" });

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

type SocketState = "connecting" | "connected" | "disconnected" | "error";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function emit(event: Record<string, unknown>): void {
  process.stdout.write(JSON.stringify(event) + "\n");
}

/**
 * Remove identifiers from text that is about to leave the process.
 *
 * Provider errors routinely embed the recipient ("... 15551234567@s.whatsapp.net
 * is not on WhatsApp"), and those strings end up in a log. Keeping the shape of
 * the message while dropping the identifier preserves the diagnostic value
 * without leaking who the message was for.
 */
function sanitize(value: unknown): string {
  let text = String(value === undefined || value === null ? "" : value);
  text = text.replace(/\s+/g, " ").trim();
  text = text.replace(/(?<![\w.+-])\+?\d{5,20}(?=@)/g, "***");
  text = text.replace(/(?<![\w.+-])\+?\d[\d\s().-]{5,22}\d(?![\w.+-])/g, "***");
  text = text.replace(/[A-Za-z0-9+/=_-]{40,}/g, "[redacted]");
  return text.length > 300 ? text.slice(0, 297) + "..." : text;
}

/** Classify a send failure without echoing provider text. */
function classifySendError(err: unknown): string {
  const status = Number(
    (err as any)?.output?.statusCode ?? (err as any)?.statusCode ?? 0
  );
  const text = String((err as any)?.message ?? "").toLowerCase();
  if (status === 401 || status === 403) return "auth-failed";
  if (status === 404) return "invalid-recipient";
  if (status === 408 || status === 428 || (status >= 500 && status < 600)) {
    return "transient";
  }
  if (text.includes("not connected") || text.includes("connection closed")) {
    return "not-connected";
  }
  if (text.includes("timed out") || text.includes("timeout")) return "transient";
  return "send-failed";
}

function parseArgs(): { authDir: string } {
  const args = process.argv.slice(2);
  let authDir = "./auth";
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--auth-dir" && i + 1 < args.length) {
      authDir = args[i + 1];
      break;
    }
  }
  return { authDir };
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

async function main(): Promise<void> {
  const { authDir } = parseArgs();

  const { state, saveCreds } = await useMultiFileAuthState(authDir);

  let sock: WASocket | null = null;
  // The real socket state. ``connected`` additionally requires an
  // authenticated user; the process merely being alive says nothing.
  let socketState: SocketState = "connecting";
  let loggedOut = false;
  let lastConnectedAt = 0;
  // A failed handshake must not spin: back off up to a minute between
  // reconnect attempts instead of hammering WhatsApp in a tight loop.
  let reconnectDelay = 1000;
  let reconnectTimer: NodeJS.Timeout | null = null;
  // Successful sends this process already answered, so a retried client_id is
  // not delivered twice. Only acknowledgements are cached; a failure releases
  // the id so the next attempt can reach WhatsApp. Bounded so a long-running
  // bridge cannot grow forever.
  const sends = new SendRegistry();

  function connectedNow(): boolean {
    return socketState === "connected" && !!sock && !!sock.user?.id;
  }

  function reportState(): "connected" | "connecting" | "disconnected" | "error" {
    if (connectedNow()) return "connected";
    if (socketState === "error") return "error";
    if (socketState === "connected") return "disconnected";
    return socketState;
  }

  function startSocket(): void {
    reconnectTimer = null;
    socketState = "connecting";
    const current = makeWASocket({
      auth: state,
      printQRInTerminal: false,
      logger: silentLogger,
    });
    sock = current;

    current.ev.on("creds.update", saveCreds);

    current.ev.on("connection.update", (update) => {
      // A socket that was replaced must not speak for its successor.
      if (sock !== current) return;
      const { connection, lastDisconnect, qr } = update;

      if (qr) {
        // Show QR in stderr for local debugging and emit structured event.
        qrcodeTerminal.generate(qr, { small: true }, (code: string) => {
          process.stderr.write(code + "\n");
        });
        emit({ type: "qr", data: qr });
      }

      if (connection === "close") {
        const statusCode =
          (lastDisconnect?.error as any)?.output?.statusCode ??
          DisconnectReason.connectionClosed;

        if (statusCode === DisconnectReason.loggedOut) {
          loggedOut = true;
          socketState = "disconnected";
          emit({ type: "status", status: "disconnected" });
          emit({ type: "error", message: "Logged out from WhatsApp" });
        } else {
          // Attempt a bounded, backed-off reconnect for transient failures.
          socketState = "disconnected";
          emit({ type: "status", status: "disconnected" });
          if (reconnectTimer === null) {
            reconnectTimer = setTimeout(() => {
              startSocket();
            }, reconnectDelay);
            reconnectDelay = Math.min(reconnectDelay * 2, 60000);
          }
        }
      } else if (connection === "open") {
        reconnectDelay = 1000;
        socketState = "connected";
        loggedOut = false;
        lastConnectedAt = Math.floor(Date.now() / 1000);
        emit({ type: "status", status: "connected" });
      }
    });

    current.ev.on("messages.upsert", (m) => {
      for (const msg of m.messages) {
        if (!msg.message || msg.key.fromMe) continue;
        const text =
          msg.message.conversation ||
          msg.message.extendedTextMessage?.text ||
          "";
        if (!text) continue;

        emit({
          type: "message",
          jid: msg.key.remoteJid || "",
          sender: msg.key.participant || msg.key.remoteJid || "",
          text,
          message_id: msg.key.id || "",
        });
      }
    });
  }

  startSocket();

  // -----------------------------------------------------------------------
  // Command processing
  // -----------------------------------------------------------------------

  async function handleSend(cmd: Record<string, unknown>): Promise<void> {
    const clientId = String(cmd.client_id ?? "");
    if (!clientId) {
      emit({
        type: "send_nack",
        client_id: "",
        code: "missing-client-id",
        message: "A send command needs a client_id",
      });
      return;
    }

    const jid = String(cmd.jid ?? "");
    const text = String(cmd.text ?? "");

    // A repeated command whose earlier send was acknowledged is answered from
    // the recorded result rather than sent again. A failure is not recorded,
    // so a retry with the same client_id attempts delivery again.
    const { reply, duplicate } = await sends.run(
      clientId,
      async (): Promise<SendReply> => {
        if (!connectedNow() || !sock) {
          // Never drop a send silently: the caller must learn it did not
          // happen. A later retry after reconnect is a fresh attempt.
          return {
            type: "send_nack",
            client_id: clientId,
            code: "not-connected",
            message: "The WhatsApp socket is not connected",
          };
        }

        // Detach from the mutable slot: a reconnect may replace it while this
        // attempt is awaiting the provider.
        const socket = sock;
        try {
          const result = await socket.sendMessage(jid, { text });
          return {
            type: "send_ack",
            client_id: clientId,
            message_id: String(result?.key?.id ?? ""),
          };
        } catch (err: unknown) {
          const failure: SendReply = {
            type: "send_nack",
            client_id: clientId,
            code: classifySendError(err),
            message: sanitize((err as any)?.message ?? "send failed"),
          };
          if (failure.code === "auth-failed") {
            loggedOut = true;
            socketState = "error";
          }
          return failure;
        }
      }
    );

    emit(duplicate ? { ...reply, duplicate: true } : reply);
  }

  function handleStatus(cmd: Record<string, unknown>): void {
    emit({
      type: "status_result",
      request_id: String(cmd.request_id ?? ""),
      state: reportState(),
      logged_out: loggedOut,
      last_connected_at: lastConnectedAt,
    });
  }

  const rl = readline.createInterface({ input: process.stdin });

  rl.on("line", (line: string) => {
    const parsed = parseCommandLine(line);
    if (isParseFailure(parsed)) {
      // Never echo the line: it is caller input and may carry a recipient.
      emit({
        type: "error",
        message:
          parsed.reason === "invalid-json"
            ? "Invalid JSON on stdin"
            : "A command must be a JSON object",
      });
      return;
    }
    const cmd = parsed.command;

    if (cmd.type === "send") {
      // Deliberately not awaited by the reader: two sends may be in flight and
      // each is answered by its own client_id.
      void handleSend(cmd).catch((err: unknown) => {
        emit({
          type: "send_nack",
          client_id: String(cmd.client_id ?? ""),
          code: "send-failed",
          message: sanitize((err as any)?.message ?? "send failed"),
        });
      });
    } else if (cmd.type === "status") {
      handleStatus(cmd);
    } else if (cmd.type === "disconnect") {
      if (reconnectTimer !== null) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (sock) {
        sock.end(undefined);
      }
      emit({ type: "status", status: "disconnected" });
      process.exit(0);
    }
  });

  rl.on("close", () => {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (sock) {
      sock.end(undefined);
    }
    process.exit(0);
  });
}

main().catch((err) => {
  emit({ type: "error", message: "Fatal: " + sanitize(err?.message ?? "startup") });
  process.exit(1);
});
