/**
 * Client-id deduplication of the WhatsApp bridge (protocol level).
 *
 * These tests drive the real compiled deduplication code, not a stand-in:
 *
 *     cd src/openjarvis/channels/whatsapp_baileys_bridge && npx tsc
 *     node --test tests/channels/test_whatsapp_bridge_registry.cjs
 *
 * ``pytest tests/channels`` runs this file through its ``.py`` wrapper and
 * skips it when Node or the build is unavailable.
 */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const registryModule = path.join(
  __dirname,
  "..",
  "..",
  "src",
  "openjarvis",
  "channels",
  "whatsapp_baileys_bridge",
  "dist",
  "send_registry.js"
);

const { SendRegistry, ACK_CACHE_LIMIT } = require(registryModule);

const ack = (clientId, messageId = "wamid.1") => ({
  type: "send_ack",
  client_id: clientId,
  message_id: messageId,
});

const nack = (clientId, code = "not-connected") => ({
  type: "send_nack",
  client_id: clientId,
  code,
  message: "not sent",
});

/** Let the registry's promise chain run one turn. */
const tick = () => new Promise((resolve) => setImmediate(resolve));

// ---------------------------------------------------------------------------
// A. Retry after a not-connected nack
// ---------------------------------------------------------------------------

test("A: a not-connected nack does not poison the client id", async () => {
  const registry = new SendRegistry();
  const attempts = [];
  let connected = false;

  const attempt = async () => {
    attempts.push(connected);
    return connected ? ack("retry-1", "wamid.retry") : nack("retry-1");
  };

  const first = await registry.run("retry-1", attempt);
  assert.equal(first.reply.type, "send_nack");
  assert.equal(first.reply.code, "not-connected");
  assert.equal(first.duplicate, false);
  assert.equal(registry.acknowledged("retry-1"), null);
  assert.equal(registry.inFlight("retry-1"), null);

  // The bridge's own reconnect loop restored the socket; the scheduler retries
  // with the key it persisted, so delivery must be attempted again.
  connected = true;
  const second = await registry.run("retry-1", attempt);

  assert.equal(second.reply.type, "send_ack");
  assert.equal(second.reply.message_id, "wamid.retry");
  assert.equal(second.duplicate, false);
  assert.deepEqual(attempts, [false, true], "the retry reached sendMessage");
  assert.equal(registry.acknowledged("retry-1").message_id, "wamid.retry");
});

// ---------------------------------------------------------------------------
// B. Retry after a transient provider failure
// ---------------------------------------------------------------------------

test("B: a transient send failure allows a second attempt with the same id", async () => {
  const registry = new SendRegistry();
  let attempts = 0;

  // The bridge converts a provider throw into a classified nack before the
  // registry sees it; that nack must not be remembered.
  const attempt = async () => {
    attempts += 1;
    try {
      if (attempts === 1) {
        throw Object.assign(new Error("Connection closed"), { statusCode: 503 });
      }
      return ack("retry-2", "wamid.after-transient");
    } catch {
      return nack("retry-2", "transient");
    }
  };

  const first = await registry.run("retry-2", attempt);
  assert.equal(first.reply.type, "send_nack");
  assert.equal(first.reply.code, "transient");
  assert.equal(attempts, 1);

  const second = await registry.run("retry-2", attempt);
  assert.equal(second.reply.type, "send_ack");
  assert.equal(second.reply.message_id, "wamid.after-transient");
  assert.equal(attempts, 2, "exactly two real send attempts occurred");
});

// ---------------------------------------------------------------------------
// C. A successful acknowledgement stays deduplicated
// ---------------------------------------------------------------------------

test("C: an acknowledged id replays its result without sending again", async () => {
  const registry = new SendRegistry();
  let attempts = 0;
  const attempt = async () => {
    attempts += 1;
    return ack("acked-1", "wamid.once");
  };

  const first = await registry.run("acked-1", attempt);
  const second = await registry.run("acked-1", attempt);

  assert.equal(first.reply.message_id, "wamid.once");
  assert.equal(first.duplicate, false);
  assert.equal(second.reply.message_id, "wamid.once");
  assert.equal(second.duplicate, true);
  assert.equal(attempts, 1, "sendMessage was called only once");
});

// ---------------------------------------------------------------------------
// D. Distinct client ids do not share results
// ---------------------------------------------------------------------------

test("D: different client ids keep separate acknowledgements", async () => {
  const registry = new SendRegistry();
  const attempts = [];

  const first = await registry.run("key-a", async () => {
    attempts.push("key-a");
    return ack("key-a", "wamid.a");
  });
  const second = await registry.run("key-b", async () => {
    attempts.push("key-b");
    return ack("key-b", "wamid.b");
  });

  assert.deepEqual(attempts, ["key-a", "key-b"]);
  assert.equal(first.reply.message_id, "wamid.a");
  assert.equal(second.reply.message_id, "wamid.b");
  assert.equal(second.duplicate, false);
  assert.equal(registry.acknowledged("key-a").client_id, "key-a");
  assert.equal(registry.acknowledged("key-b").client_id, "key-b");
});

// ---------------------------------------------------------------------------
// E. Concurrent duplicates cannot send twice
// ---------------------------------------------------------------------------

test("E: concurrent requests for one id share a single send", async () => {
  const registry = new SendRegistry();
  let attempts = 0;
  let finish;

  const attempt = () => {
    attempts += 1;
    return new Promise((resolve) => {
      finish = resolve;
    });
  };

  const first = registry.run("concurrent-1", attempt);
  const second = registry.run("concurrent-1", attempt);
  await tick();

  assert.equal(attempts, 1, "the duplicate joined the in-flight attempt");
  assert.equal(registry.inFlight("concurrent-1") !== null, true);

  finish(ack("concurrent-1", "wamid.shared"));
  const [a, b] = await Promise.all([first, second]);

  assert.equal(a.reply.message_id, "wamid.shared");
  assert.equal(b.reply.message_id, "wamid.shared");
  assert.equal(a.duplicate, false);
  assert.equal(b.duplicate, true);
  assert.equal(attempts, 1);
  assert.equal(registry.acknowledged("concurrent-1").message_id, "wamid.shared");
});

test("E3: a thrown attempt releases the id instead of leaking the entry", async () => {
  const registry = new SendRegistry();
  let attempts = 0;

  const failing = async () => {
    attempts += 1;
    throw new Error("boom");
  };

  await assert.rejects(registry.run("thrown-1", failing), /boom/);
  assert.equal(registry.inFlight("thrown-1"), null);
  assert.equal(registry.acknowledged("thrown-1"), null);

  const recovered = await registry.run("thrown-1", async () => {
    attempts += 1;
    return ack("thrown-1", "wamid.after-throw");
  });

  assert.equal(recovered.reply.type, "send_ack");
  assert.equal(attempts, 2);
});

test("E2: a failed in-flight attempt is not left poisoning the id", async () => {
  const registry = new SendRegistry();
  let attempts = 0;
  let finish;

  const failing = () => {
    attempts += 1;
    return new Promise((resolve) => {
      finish = resolve;
    });
  };

  const first = registry.run("concurrent-2", failing);
  const second = registry.run("concurrent-2", failing);
  await tick();
  assert.equal(attempts, 1);

  finish(nack("concurrent-2", "transient"));
  const [a, b] = await Promise.all([first, second]);
  assert.equal(a.reply.type, "send_nack");
  assert.equal(b.reply.type, "send_nack");
  assert.equal(registry.inFlight("concurrent-2"), null);

  const third = await registry.run("concurrent-2", async () => {
    attempts += 1;
    return ack("concurrent-2", "wamid.recovered");
  });

  assert.equal(third.reply.type, "send_ack");
  assert.equal(third.reply.message_id, "wamid.recovered");
  assert.equal(attempts, 2);
});

// ---------------------------------------------------------------------------
// F. An uncertain outcome is never turned into a definitive nack
// ---------------------------------------------------------------------------

test("F: a hung send stays uncertain instead of becoming a nack", async () => {
  const registry = new SendRegistry();
  let attempts = 0;

  const hung = () => {
    attempts += 1;
    return new Promise(() => {});
  };

  const first = registry.run("uncertain-1", hung);
  const duplicate = registry.run("uncertain-1", hung);

  // Nothing is emitted and nothing is cached: the Python caller times out and
  // holds the notification as uncertain. It must not receive a send_nack that
  // would trigger the automatic retry path.
  const settled = await Promise.race([
    first.then((outcome) => outcome.reply.type),
    new Promise((resolve) => setTimeout(() => resolve("pending"), 50)),
  ]);

  assert.equal(settled, "pending");
  assert.equal(attempts, 1, "the duplicate did not start a second send");
  assert.equal(registry.acknowledged("uncertain-1"), null);
  assert.equal(registry.inFlight("uncertain-1") !== null, true);

  // A different notification is unaffected by the stuck entry.
  const other = await registry.run("uncertain-2", async () =>
    ack("uncertain-2", "wamid.other")
  );
  assert.equal(other.reply.type, "send_ack");
  // The stuck attempt is still the only provider call: the other id is
  // independent and does not count as an attempt on this one.
  assert.equal(attempts, 1);

  // Keep the never-settling promises referenced; no outcome is asserted on
  // them because an unanswered send has none.
  void duplicate;
});

// ---------------------------------------------------------------------------
// Bounded memory
// ---------------------------------------------------------------------------

test("the acknowledged cache is bounded", async () => {
  const registry = new SendRegistry(2);

  await registry.run("oldest", async () => ack("oldest"));
  await registry.run("middle", async () => ack("middle"));
  await registry.run("newest", async () => ack("newest"));

  assert.equal(registry.acknowledged("oldest"), null);
  assert.equal(registry.acknowledged("middle").client_id, "middle");
  assert.equal(registry.acknowledged("newest").client_id, "newest");
  assert.equal(ACK_CACHE_LIMIT, 500);
});
