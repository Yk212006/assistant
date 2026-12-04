import { useEffect } from 'react';
import { Cloud, CloudOff, HardDriveDownload } from 'lucide-react';
import {
  MODE_CENTRAL,
  flushOutbox,
  installReconnectListener,
  useChatSyncStore,
} from '../../lib/chat-sync';

// Central NICO and the local fallback are different things, and this says
// which one this device is in: "Central NICO" means it is talking to the one
// shared server (so the conversation is on every authorized device), while
// "Local fallback" means new messages are only queued here. A queued message
// is never presented as an answer, and nothing is answered by a local model.
export function SyncBadge() {
  const mode = useChatSyncStore((s) => s.mode);
  const pending = useChatSyncStore((s) => s.pending);
  const lastError = useChatSyncStore((s) => s.lastError);

  useEffect(() => {
    installReconnectListener();
  }, []);

  const central = mode === MODE_CENTRAL && pending === 0;
  const label = central
    ? 'Central NICO'
    : pending > 0
      ? `Local fallback · ${pending} queued`
      : 'Local fallback';
  const title = central
    ? 'Synced with the central NICO server — this conversation is shared with your other devices.'
    : [
        "NICO's server is unreachable, so new messages are queued on this device.",
        'Local desktop capabilities (screen, shortcuts, apps) still work.',
        lastError ? `Last error: ${lastError}` : '',
      ]
        .filter(Boolean)
        .join('\n');
  const Icon = central ? Cloud : pending > 0 ? HardDriveDownload : CloudOff;

  return (
    <button
      onClick={() => {
        if (pending > 0) void flushOutbox();
      }}
      className="flex items-center gap-1.5 px-2 py-1 rounded-md text-xs mr-auto"
      style={{
        color: central ? 'var(--color-text-tertiary)' : 'var(--color-warning, #d97706)',
        background: 'transparent',
        border: 'none',
        cursor: pending > 0 ? 'pointer' : 'default',
      }}
      title={title}
      aria-label={label}
      disabled={central}
    >
      <Icon size={14} />
      {label}
    </button>
  );
}
