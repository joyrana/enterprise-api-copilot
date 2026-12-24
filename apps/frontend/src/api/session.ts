/**
 * Browser session for the platform token. sessionStorage (not localStorage) so the token
 * does not outlive the tab; all access is guarded because storage can be unavailable.
 */
import { createClient } from './client.ts';

const KEY = 'copilot.token';
const CONVERSATION_KEY = 'copilot.conversation';
const listeners = new Set<() => void>();

function read(key: string): string | null {
  try {
    return globalThis.sessionStorage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

function write(key: string, value: string | null): void {
  try {
    if (value) {
      globalThis.sessionStorage?.setItem(key, value);
    } else {
      globalThis.sessionStorage?.removeItem(key);
    }
  } catch {
    // storage unavailable: the user signs in again next time
  }
}

export function getToken(): string | null {
  return read(KEY);
}

export function setToken(token: string | null): void {
  if (!token) write(CONVERSATION_KEY, null); // the next user must not see it
  write(KEY, token);
  listeners.forEach((notify) => notify());
}

/** For `useSyncExternalStore`: called whenever the token changes. */
export function onTokenChange(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The conversation open in this tab, so a reload does not lose it. */
export const getConversationId = (): string | null => read(CONVERSATION_KEY);
export const setConversationId = (id: string | null): void => write(CONVERSATION_KEY, id);

/** Same-origin client. A 401 means the token is no longer good: back to sign-in. */
export const platform = createClient({ getToken, onUnauthorized: () => setToken(null) });
