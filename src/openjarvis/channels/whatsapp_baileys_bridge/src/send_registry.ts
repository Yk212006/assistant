/**
 * Client-id deduplication for outbound WhatsApp sends.
 *
 * The scheduler persists one idempotency key per notification and reuses it on
 * every delivery attempt. The bridge therefore has to answer two questions
 * with that single key:
 *
 * * "did this message already go out?" -- then replay the acknowledgement
 *   instead of sending it twice;
 * * "may I try again?" -- after a definitive failure, the same key must be
 *   allowed to perform a fresh send attempt.
 *
 * Only **positive** acknowledgements are remembered. A `send_nack` says the
 * message did not happen (the socket was down, the provider returned a
 * retryable error, the recipient was invalid), so caching it would turn a
 * temporary failure into a permanent one: every later retry with that key
 * would be answered from the cache without ever touching the socket. That was
 * the retry-poisoning defect this module exists to prevent.
 *
 * Uncertain delivery is deliberately *not* modelled here. When a send never
 * produces a reply, the Python caller times out and holds the notification as
 * uncertain; the entry stays in flight and a duplicate request waits for the
 * same attempt rather than starting a second one, so an unanswered send is
 * never silently converted into a retryable failure. A send that never settles
 * keeps its in-flight entry for the life of the process; that is deliberate,
 * because starting a fresh send after a timeout could duplicate a message, and
 * only a bridge restart clears the entry.
 *
 * The acknowledgement cache is bounded (``ACK_CACHE_LIMIT``): once it is full
 * the oldest entry is dropped, so an id older than that many acknowledged sends
 * is no longer recognised and could be sent again. The cache is process-local
 * and lost when the bridge exits; exactly-once delivery is not claimed.
 */

export interface SendReply {
  type: "send_ack" | "send_nack";
  client_id: string;
  message_id?: string;
  code?: string;
  message?: string;
  /** Emitted verbatim as a protocol event. */
  [key: string]: unknown;
}

/** The network operation that performs one real send attempt. */
export type SendAttempt = () => Promise<SendReply>;

export interface SendOutcome {
  /** The acknowledgement to emit, already correlated by ``client_id``. */
  reply: SendReply;
  /** True when this answer replays a settled ack or joins an in-flight send. */
  duplicate: boolean;
}

/** How many acknowledged sends are remembered before the oldest is dropped. */
export const ACK_CACHE_LIMIT = 500;

export class SendRegistry {
  /** Settled acknowledgements, keyed by the caller's client id. */
  private readonly acknowledgedSends = new Map<string, SendReply>();
  /** Sends currently on the wire, keyed by the caller's client id. */
  private readonly inFlightSends = new Map<string, Promise<SendReply>>();
  private readonly limit: number;

  constructor(limit: number = ACK_CACHE_LIMIT) {
    this.limit = Number.isFinite(limit) && limit > 0 ? Math.floor(limit) : 500;
  }

  /** The recorded acknowledgement for ``clientId``, or ``null``. */
  acknowledged(clientId: string): SendReply | null {
    return this.acknowledgedSends.get(clientId) ?? null;
  }

  /** The attempt already running for ``clientId``, or ``null``. */
  inFlight(clientId: string): Promise<SendReply> | null {
    return this.inFlightSends.get(clientId) ?? null;
  }

  /**
   * Run ``attempt`` at most once at a time per client id.
   *
   * - A previously acknowledged id is answered from the cache; ``attempt`` is
   *   never called.
   * - A concurrent request for the same id joins the running attempt instead
   *   of starting a second one, so two duplicates cannot both send.
   * - A negative acknowledgement is returned but not remembered, so the next
   *   request with that id runs ``attempt`` again.
   */
  async run(clientId: string, attempt: SendAttempt): Promise<SendOutcome> {
    const settled = this.acknowledgedSends.get(clientId);
    if (settled) {
      return { reply: settled, duplicate: true };
    }

    const running = this.inFlightSends.get(clientId);
    if (running) {
      return { reply: await running, duplicate: true };
    }

    // ``then`` (not a direct call) keeps a synchronous throw inside the
    // attempt from escaping with the in-flight entry half-registered.
    const pending = Promise.resolve().then(attempt);
    this.inFlightSends.set(clientId, pending);
    try {
      const reply = await pending;
      if (reply.type === "send_ack") {
        this.remember(clientId, reply);
      }
      return { reply, duplicate: false };
    } finally {
      if (this.inFlightSends.get(clientId) === pending) {
        this.inFlightSends.delete(clientId);
      }
    }
  }

  /**
   * Record one acknowledgement, evicting the oldest id past the bound.
   *
   * Eviction makes room for a long-lived bridge at the cost of forgetting very
   * old ids: a retry of an evicted id is a fresh send, not a replay.
   */
  private remember(clientId: string, reply: SendReply): void {
    this.acknowledgedSends.set(clientId, reply);
    while (this.acknowledgedSends.size > this.limit) {
      const oldest = this.acknowledgedSends.keys().next();
      if (oldest.done) break;
      this.acknowledgedSends.delete(oldest.value);
    }
  }
}
