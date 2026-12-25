import { createContext, useContext } from 'react';
import type { AuthConfig, Me } from '@/api/client';

export interface Auth {
  config: AuthConfig;
  me: Me;
  /** Environment new requests run against. */
  environment: string;
  setEnvironment: (environment: string) => void;
  signOut: () => void;
}

export const AuthContext = createContext<Auth | null>(null);

export function useAuth(): Auth {
  const auth = useContext(AuthContext);
  if (!auth) throw new Error('useAuth needs <AuthGate>');
  return auth;
}

/** Whether this person may decide on a run: an approver, but never the one who asked. */
export function mayDecide(me: Me, requestedBy: string): boolean {
  return (
    me.subject !== requestedBy && me.roles.some((role) => role === 'approver' || role === 'admin')
  );
}
