/**
 * Validation for one line of bridge stdin.
 *
 * The bridge speaks JSON lines, and the reader must survive a line that is not
 * a JSON object. ``JSON.parse("null")`` succeeds but yields ``null``, so an
 * unguarded ``cmd.type`` access would throw inside the readline callback and
 * terminate the whole process. Rejecting everything that is not a plain object
 * keeps the reader alive and gives the caller a fixed, identifier-free error
 * instead of echoing whatever arrived.
 */

export type ParseFailure = "invalid-json" | "not-an-object";

export type ParsedCommand =
  | { ok: true; command: Record<string, unknown> }
  | { ok: false; reason: ParseFailure };

/**
 * True when parsing failed. An explicit predicate (rather than relying on
 * discriminant narrowing) keeps the bridge's error branch typed with
 * ``strict: false``, where control-flow narrowing of a boolean literal union
 * is not applied.
 */
export function isParseFailure(
  parsed: ParsedCommand
): parsed is { ok: false; reason: ParseFailure } {
  return !parsed.ok;
}

/** Parse one stdin line, accepting only a non-null, non-array JSON object. */
export function parseCommandLine(line: string): ParsedCommand {
  let value: unknown;
  try {
    value = JSON.parse(line);
  } catch {
    return { ok: false, reason: "invalid-json" };
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return { ok: false, reason: "not-an-object" };
  }
  return { ok: true, command: value as Record<string, unknown> };
}
