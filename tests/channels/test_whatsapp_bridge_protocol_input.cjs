/**
 * Bridge stdin validation.
 *
 * These tests drive the real compiled validator:
 *
 *     cd src/openjarvis/channels/whatsapp_baileys_bridge && npx tsc
 *     node --test tests/channels/test_whatsapp_bridge_protocol_input.cjs
 *
 * ``pytest tests/channels`` runs this file through its ``.py`` wrapper.
 */
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const inputModule = path.join(
  __dirname,
  "..",
  "..",
  "src",
  "openjarvis",
  "channels",
  "whatsapp_baileys_bridge",
  "dist",
  "protocol_input.js"
);

const { parseCommandLine } = require(inputModule);

test("a valid command object is accepted unchanged", () => {
  const parsed = parseCommandLine(
    JSON.stringify({
      type: "send",
      client_id: "key-1",
      jid: "15551234567@s.whatsapp.net",
      text: "hello",
    })
  );

  assert.equal(parsed.ok, true);
  assert.equal(parsed.command.type, "send");
  assert.equal(parsed.command.client_id, "key-1");
  assert.equal(parsed.command.text, "hello");
});

test("a null JSON value is rejected instead of crashing the reader", () => {
  const parsed = parseCommandLine("null");

  assert.equal(parsed.ok, false);
  assert.equal(parsed.reason, "not-an-object");
});

test("primitive JSON values are rejected where an object is required", () => {
  for (const line of ["42", '"a string"', "true", "false"]) {
    const parsed = parseCommandLine(line);
    assert.equal(parsed.ok, false, line);
    assert.equal(parsed.reason, "not-an-object", line);
  }
});

test("JSON arrays are rejected", () => {
  for (const line of ["[]", "[1, 2, 3]", '[{"type":"send"}]']) {
    const parsed = parseCommandLine(line);
    assert.equal(parsed.ok, false, line);
    assert.equal(parsed.reason, "not-an-object", line);
  }
});

test("malformed JSON is reported without echoing the input", () => {
  const secret = "15551234567@s.whatsapp.net";
  const parsed = parseCommandLine('{"type":"send","jid":' + secret);

  assert.equal(parsed.ok, false);
  assert.equal(parsed.reason, "invalid-json");
  // The failure is a fixed reason code: caller input is never copied into the
  // value that the bridge may emit.
  assert.equal(JSON.stringify(parsed).includes(secret), false);
});

test("an empty line is a parse failure, not a thrown error", () => {
  const parsed = parseCommandLine("");

  assert.equal(parsed.ok, false);
  assert.equal(parsed.reason, "invalid-json");
});

test("a failure never carries a command field", () => {
  for (const line of ["null", "0", "[]", "{"]) {
    const parsed = parseCommandLine(line);
    assert.equal(parsed.ok, false, line);
    assert.equal(Object.prototype.hasOwnProperty.call(parsed, "command"), false);
  }
});
