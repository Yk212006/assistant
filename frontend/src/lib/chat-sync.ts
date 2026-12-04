// Client-side delivery for the NICO desktop app.
//
// The server keeps the conversation (see openjarvis/server/multidevice.py);
// this is the client half. Every message carries a client message id, so a
// retry after a lost acknowledgement cannot create a duplicate on the server,
// which deduplicates on that same id. A message the server cannot be reached
// for waits in a durable outbox and is replayed in order once the connection
// returns: that ordering is the outbox's whole point, so replay stops at the
// first failure instead of skipping ahead.
//
// Local fallback means "only local capabilities are available": the message
// is queued, not answered by a second, local intelligence. Nothing here
// starts or calls a local model, and a queued message is never presented as
// an answer. This mirrors openjarvis/nico/client_sync.py for the desktop
// runtime, where the outbox is localStorage rather than SQLite.

import { create } from 'zustand';
import type { ChatMessage } from '../types';
import { authHeaders, getBase } from './api';
import { generateId, useAppStore } from './store';
import { timeZoneHeaders } from './timezone';

export const MODE_CENTRAL = 'central';
export const MODE_LOCAL_FALLBACK = 'local-fallback';
export type ChatSyncMode = typeof MODE_CENTRAL | typeof MODE_LOCAL_FALLBACK;

export interface QueuedMessage {
  clientMessageId: string;
  conversationId: string;
  model: string;
  content: string;
  createdAt: number;
  attempts: number;
}

const OUTBOX_KEY = 'nico.chat.outbox.v1';
// The queue is bounded so it cannot grow without limit while the server is
// away. Reaching the bound refuses the *new* message and tells the user;
// it never discards an older one, because that text cannot be recovered.
export const MAX_OUTBOX = 200;

export class OutboxFullError extends Error {
  constructor() {
    super(
      `The offline queue is full (${MAX_OUTBOX} messages). Reconnect to ` +
        'NICO before queuing more.',
    );
    this.name = 'OutboxFullError';
  }
}

function loadOutbox(): QueuedMessage[] {
  try {
    const raw = localStorage.getItem(OUTBOX_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is QueuedMessage =>
        !!entry &&
        typeof entry.clientMessageId === 'string' &&
        typeof entry.conversationId === 'string' &&
        typeof entry.content === 'string',
    );
  } catch {
    return [];
  }
}

function saveOutbox(messages: QueuedMessage[]): void {
  try {
    localStorage.setItem(OUTBOX_KEY, JSON.stringify(messages));
  } catch {
    // A full or unavailable localStorage must not stop the chat itself:
    // the message stays in memory and the reply still reaches the user.
  }
}

// A transport failure means the server was not reached at all, which is the
// only case where queueing helps. An HTTP error response means the server
// answered and rejected the request, so replaying it would fail again.
export function isTransportFailure(error: unknown): boolean {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) return true;
  if (error instanceof TypeError) return true;
  const message = error instanceof Error ? error.message : String(error ?? '');
  return (
    message === 'Failed to fetch' ||
    message === 'Load failed' ||
    message === 'NetworkError when attempting to fetch resource.' ||
    message === 'fetch failed'
  );
}

export function pendingMessages(): QueuedMessage[] {
  return loadOutbox();
}

interface ChatSyncState {
  mode: ChatSyncMode;
  pending: number;
  lastError: string;
  setMode: (mode: ChatSyncMode) => void;
  setLastError: (message: string) => void;
  refresh: () => void;
}

export const useChatSyncStore = create<ChatSyncState>((set, get) => ({
  mode: MODE_CENTRAL,
  pending: pendingMessages().length,
  lastError: '',
  setMode: (mode) => {
    if (get().mode !== mode) set({ mode });
  },
  setLastError: (lastError) => set({ lastError }),
  refresh: () => set({ pending: pendingMessages().length }),
}));

// Hold one message for replay. A repeat id returns the first one, so a retry
// driven by a UI double-submit cannot queue the same text twice.
export function queueForReplay(
  conversationId: string,
  content: string,
  model: string,
  clientMessageId: string,
): QueuedMessage {
  const outbox = loadOutbox();
  const existing = outbox.find((entry) => entry.clientMessageId === clientMessageId);
  if (!existing && outbox.length >= MAX_OUTBOX) {
    throw new OutboxFullError();
  }
  const queued: QueuedMessage = existing ?? {
    clientMessageId,
    conversationId,
    model,
    content,
    createdAt: Date.now(),
    attempts: 0,
  };
  if (!existing) {
    outbox.push(queued);
    saveOutbox(outbox);
  }
  const store = useChatSyncStore.getState();
  store.setMode(MODE_LOCAL_FALLBACK);
  store.refresh();
  return queued;
}

function acknowledge(clientMessageId: string): boolean {
  const outbox = loadOutbox();
  const remaining = outbox.filter((entry) => entry.clientMessageId !== clientMessageId);
  if (remaining.length === outbox.length) return false;
  saveOutbox(remaining);
  useChatSyncStore.getState().refresh();
  return true;
}

// The history the server needs for the queued turn: the conversation as this
// device holds it, including the message being replayed (the server
// deduplicates it on the same client message id, so it is not stored twice).
function historyFor(conversationId: string): Array<{ role: string; content: string }> {
  const state = useAppStore.getState();
  const conversation = state.conversations.find((item) => item.id === conversationId);
  const messages =
    conversation?.messages ?? (state.activeId === conversationId ? state.messages : []);
  return messages
    .filter((message) => message.content)
    .map((message) => ({ role: message.role, content: message.content }));
}

async function postChat(body: Record<string, unknown>): Promise<unknown> {
  const response = await fetch(`${getBase()}/v1/chat/completions`, {
    method: 'POST',
    headers: authHeaders({
      'Content-Type': 'application/json',
      ...timeZoneHeaders(),
    }),
    body: JSON.stringify({ ...body, stream: false }),
  });
  if (!response.ok) {
    throw new Error(`Chat request failed: ${response.status}`);
  }
  return response.json();
}

// Replay queued messages in the order they were queued. Each one is
// acknowledged only after the server accepted it, so a failure part-way
// leaves the rest queued in order rather than skipping or reordering them.
export async function flushOutbox(): Promise<{
  delivered: number;
  remaining: number;
}> {
  let delivered = 0;
  for (const entry of pendingMessages()) {
    const messages = historyFor(entry.conversationId);
    if (messages.length === 0) {
      // The conversation was deleted on this device. Replaying the message
      // would append it to nothing, so it is dropped rather than sent into
      // an unrelated conversation.
      acknowledge(entry.clientMessageId);
      continue;
    }
    try {
      const reply = (await postChat({
        model: entry.model,
        messages,
        // This device's local id is the key that names the server-side
        // conversation, so a replay joins the same one as the first send.
        conversation_key: entry.conversationId,
        client_message_id: entry.clientMessageId,
      })) as {
        id?: string;
        choices?: Array<{ message?: { content?: string } }>;
      };
      acknowledge(entry.clientMessageId);
      delivered += 1;
      const content = String(reply?.choices?.[0]?.message?.content ?? '');
      if (content) {
        const assistant: ChatMessage = {
          id: typeof reply?.id === 'string' && reply.id ? reply.id : generateId(),
          role: 'assistant',
          content,
          timestamp: Date.now(),
        };
        useAppStore.getState().addMessage(entry.conversationId, assistant);
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      const store = useChatSyncStore.getState();
      store.setLastError(message);
      if (isTransportFailure(error)) store.setMode(MODE_LOCAL_FALLBACK);
      // A rejected message is kept: the user's text is never thrown away.
      // Either way the replay stops here so later messages cannot overtake
      // it in the conversation's order.
      break;
    }
  }
  const remaining = pendingMessages().length;
  const store = useChatSyncStore.getState();
  store.refresh();
  if (remaining === 0) {
    store.setMode(MODE_CENTRAL);
    store.setLastError('');
  }
  return { delivered, remaining };
}

// The in-conversation notice that marks a queued message. It is this
// device's own text rather than a reply, so it is dropped from the history
// every later request sends to the server.
export const LOCAL_FALLBACK_NOTICE =
  '**Local fallback** — NICO’s server is unreachable right now, so this ' +
  'message is queued and will be sent when it is back. Local desktop ' +
  'capabilities (screen, shortcuts, apps) still work.';

export function isLocalFallbackNotice(content: string): boolean {
  return content.trimStart().startsWith('**Local fallback**');
}

let reconnectInstalled = false;

// One listener for reconnection, installed once. Nothing polls: the browser's
// own `online` event and the panel becoming visible are the signals.
export function installReconnectListener(): void {
  if (reconnectInstalled || typeof window === 'undefined') return;
  reconnectInstalled = true;
  const attempt = () => {
    if (pendingMessages().length > 0) void flushOutbox();
  };
  window.addEventListener('online', attempt);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') attempt();
  });
}
