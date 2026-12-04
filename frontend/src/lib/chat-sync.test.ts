import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// The desktop client half of multi-device chat: a message the server cannot
// be reached for waits in a durable outbox, replay is ordered, a retry never
// duplicates a turn, and the UI can tell central NICO from the local
// fallback. These run against the real module the desktop app uses, not the
// Python reference implementation.

const fetchMock = vi.fn<typeof fetch>();

class MemoryStorage {
  private store = new Map<string, string>();
  getItem(k: string): string | null {
    return this.store.has(k) ? (this.store.get(k) as string) : null;
  }
  setItem(k: string, v: string): void {
    this.store.set(k, String(v));
  }
  removeItem(k: string): void {
    this.store.delete(k);
  }
  clear(): void {
    this.store.clear();
  }
}

beforeEach(() => {
  vi.resetModules();
  fetchMock.mockReset();
  globalThis.fetch = fetchMock;
  (globalThis as unknown as { localStorage: MemoryStorage }).localStorage =
    new MemoryStorage();
});

afterEach(() => {
  (globalThis as unknown as { localStorage?: MemoryStorage }).localStorage =
    undefined;
});

async function freshModules() {
  const store = await import('./store');
  const sync = await import('./chat-sync');
  return { store, sync };
}

function okReply(content: string, id = 'chatcmpl-1'): Response {
  return new Response(
    JSON.stringify({ id, choices: [{ message: { role: 'assistant', content } }] }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  );
}

function seedConversation(store: Awaited<ReturnType<typeof freshModules>>['store']) {
  const app = store.useAppStore.getState();
  const conversationId = app.createConversation('test-model');
  app.addMessage(conversationId, {
    id: 'user-1',
    role: 'user',
    content: 'what is 2+2?',
    timestamp: Date.now(),
  });
  return conversationId;
}

describe('desktop outbox', () => {
  it('queues an undeliverable message and reports the local fallback', async () => {
    const { sync } = await freshModules();

    const queued = sync.queueForReplay('conv-1', 'queued text', 'm', 'cm-1');

    expect(queued.clientMessageId).toBe('cm-1');
    expect(sync.pendingMessages()).toHaveLength(1);
    expect(sync.useChatSyncStore.getState().mode).toBe(sync.MODE_LOCAL_FALLBACK);
    expect(sync.useChatSyncStore.getState().pending).toBe(1);
    // A duplicate submission does not queue the same text twice.
    sync.queueForReplay('conv-1', 'queued text', 'm', 'cm-1');
    expect(sync.pendingMessages()).toHaveLength(1);
  });

  it('replays a queued message with its id and joins the same conversation', async () => {
    const { store, sync } = await freshModules();
    const conversationId = seedConversation(store);
    sync.queueForReplay(conversationId, 'what is 2+2?', 'test-model', 'cm-1');
    fetchMock.mockResolvedValue(okReply('four'));

    const result = await sync.flushOutbox();

    expect(result).toEqual({ delivered: 1, remaining: 0 });
    expect(sync.pendingMessages()).toHaveLength(0);
    expect(sync.useChatSyncStore.getState().mode).toBe(sync.MODE_CENTRAL);

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain('/v1/chat/completions');
    const body = JSON.parse(String((init as RequestInit).body));
    expect(body.stream).toBe(false);
    expect(body.conversation_key).toBe(conversationId);
    expect(body.client_message_id).toBe('cm-1');

    // The reply lands in this device's copy of the same conversation.
    const conversation = store.useAppStore
      .getState()
      .conversations.find((item) => item.id === conversationId);
    const messages = conversation?.messages ?? [];
    expect(messages[messages.length - 1]?.content).toBe('four');
  });

  it('stops at the first failure and keeps the queue in order', async () => {
    const { store, sync } = await freshModules();
    const conversationId = seedConversation(store);
    sync.queueForReplay(conversationId, 'first', 'test-model', 'cm-1');
    sync.queueForReplay(conversationId, 'second', 'test-model', 'cm-2');
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));

    const result = await sync.flushOutbox();

    expect(result.delivered).toBe(0);
    expect(result.remaining).toBe(2);
    expect(sync.pendingMessages().map((m) => m.clientMessageId)).toEqual([
      'cm-1',
      'cm-2',
    ]);
    expect(sync.useChatSyncStore.getState().mode).toBe(sync.MODE_LOCAL_FALLBACK);
    // Nothing overtook the first message.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('refuses a new message when the queue is full instead of dropping one', async () => {
    const { sync } = await freshModules();
    for (let index = 0; index < sync.MAX_OUTBOX; index += 1) {
      sync.queueForReplay('conv-1', `message ${index}`, 'm', `cm-${index}`);
    }

    expect(() =>
      sync.queueForReplay('conv-1', 'one too many', 'm', 'cm-over'),
    ).toThrow(sync.OutboxFullError);

    // Nothing already waiting was discarded to make room.
    const queued = sync.pendingMessages();
    expect(queued).toHaveLength(sync.MAX_OUTBOX);
    expect(queued[0].clientMessageId).toBe('cm-0');
  });

  it('does not queue or replay when the server answered', async () => {
    const { store, sync } = await freshModules();
    const conversationId = seedConversation(store);
    fetchMock.mockResolvedValue(okReply('four'));
    sync.queueForReplay(conversationId, 'what is 2+2?', 'test-model', 'cm-1');

    await sync.flushOutbox();
    const second = await sync.flushOutbox();

    expect(second).toEqual({ delivered: 0, remaining: 0 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('transport classification', () => {
  it('treats a network failure as a transport failure', async () => {
    const { sync } = await freshModules();
    expect(sync.isTransportFailure(new TypeError('Failed to fetch'))).toBe(true);
    expect(sync.isTransportFailure(new Error('Load failed'))).toBe(true);
  });

  it('does not treat a server rejection as a transport failure', async () => {
    const { sync } = await freshModules();
    expect(sync.isTransportFailure(new Error('Chat request failed: 500'))).toBe(
      false,
    );
    expect(sync.isTransportFailure(new Error('Chat request failed: 400'))).toBe(
      false,
    );
  });
});

describe('local fallback notice', () => {
  it('is recognisable so it is never replayed as model history', async () => {
    const { sync } = await freshModules();
    expect(sync.isLocalFallbackNotice(sync.LOCAL_FALLBACK_NOTICE)).toBe(true);
    expect(sync.isLocalFallbackNotice('four')).toBe(false);
  });
});
