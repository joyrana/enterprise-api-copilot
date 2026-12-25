/**
 * Sign-in for the web app. The platform says how (`GET /api/v1/auth/config`):
 *
 * - `oidc`: authorization code flow with PKCE at the identity provider. The app is a public
 *   client: it holds no secret, and never sees a password.
 * - `dev`: synthetic users of a local installation.
 *
 * Tokens live in sessionStorage (they end with the tab) and are renewed in the background.
 */
import { UserManager, WebStorageStateStore, type User } from 'oidc-client-ts';
import type { AuthConfig } from './client.ts';
import { platform, setToken } from './session.ts';

export const CALLBACK_PATH = '/auth/callback';

let manager: UserManager | null = null;
let configPromise: Promise<AuthConfig> | null = null;

/** Loaded once; a failure is not cached, so signing in can be tried again. */
export function authConfig(): Promise<AuthConfig> {
  configPromise ??= platform.authConfig().catch((err: unknown) => {
    configPromise = null;
    throw err;
  });
  return configPromise;
}

function oidc(config: AuthConfig): UserManager {
  if (manager) return manager;
  if (!config.issuer || !config.web_client_id) {
    throw new Error('Sign-in is not configured: the platform names no issuer or web client.');
  }
  const { origin } = globalThis.location;
  manager = new UserManager({
    authority: config.issuer,
    client_id: config.web_client_id,
    redirect_uri: `${origin}${CALLBACK_PATH}`,
    post_logout_redirect_uri: origin,
    response_type: 'code', // PKCE is always used with it
    scope: config.scopes ?? 'openid profile',
    automaticSilentRenew: true,
    userStore: new WebStorageStateStore({ store: globalThis.sessionStorage }),
    stateStore: new WebStorageStateStore({ store: globalThis.sessionStorage }),
  });
  manager.events.addUserLoaded((user: User) => setToken(user.access_token));
  manager.events.addAccessTokenExpired(() => setToken(null));
  manager.events.addUserSignedOut(() => setToken(null));
  return manager;
}

/** Only paths of this app: a crafted link must not send the user elsewhere after sign-in. */
export function safeReturnPath(value: unknown): string {
  return typeof value === 'string' && /^\/(?![/\\])/.test(value) && value !== CALLBACK_PATH
    ? value
    : '/chat';
}

/** Leaves the page for the identity provider. */
export async function startSignIn(config: AuthConfig, returnTo: string): Promise<void> {
  await oidc(config).signinRedirect({ state: safeReturnPath(returnTo) });
}

let callback: Promise<string> | null = null;

/** Handles the provider's redirect; returns where the user wanted to go. The code in the URL
 * works once, so repeated calls (React strict mode) share one exchange. */
export function finishSignIn(): Promise<string> {
  callback ??= exchangeCode();
  return callback;
}

async function exchangeCode(): Promise<string> {
  const user = await oidc(await authConfig()).signinCallback();
  if (!user) throw new Error('The identity provider returned no user.');
  setToken(user.access_token);
  return safeReturnPath(user.state);
}

/** After a reload: pick the session up again and keep renewing it. */
export async function resumeSession(): Promise<void> {
  const config = await authConfig();
  if (config.mode !== 'oidc') return;
  const user = await oidc(config).getUser();
  setToken(user && !user.expired ? user.access_token : null);
}

export async function devSignIn(subject: string): Promise<void> {
  setToken((await platform.devToken(subject)).access_token);
}

export async function signOut(): Promise<void> {
  setToken(null);
  const config = await authConfig();
  if (config.mode === 'oidc') await oidc(config).signoutRedirect();
}
