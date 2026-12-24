import { useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import type { AuthConfig, Me } from '@/api/client';
import { getToken, onTokenChange, platform } from '@/api/session';
import {
  CALLBACK_PATH,
  authConfig,
  devSignIn,
  finishSignIn,
  resumeSession,
  signOut,
  startSignIn,
} from '@/api/auth';
import { AuthContext } from './AuthContext';

const text = (err: unknown): string => (err instanceof Error ? err.message : 'Sign-in failed');

/** Shows the app to signed-in users and the sign-in page to everyone else. */
export function AuthGate({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const token = useSyncExternalStore(onTokenChange, getToken);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [ready, setReady] = useState(false);
  const [me, setMe] = useState<Me | null>(null);
  const [environment, setEnvironment] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const isCallback = location.pathname === CALLBACK_PATH;

  useEffect(() => {
    let current = true;
    void (async () => {
      try {
        const loaded = await authConfig();
        if (!current) return;
        setConfig(loaded);
        if (isCallback) navigate(await finishSignIn(), { replace: true });
        else await resumeSession();
      } catch (err) {
        if (current) setError(text(err));
        if (current && isCallback) navigate('/chat', { replace: true });
      } finally {
        if (current) setReady(true);
      }
    })();
    return () => {
      current = false;
    };
    // Once per page load: the callback URL is replaced as soon as it was handled.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!token) setMe(null); // a renewed token keeps the page as it is
    if (!token || !ready) return;
    let current = true;
    platform
      .me()
      .then((loaded) => current && setMe(loaded))
      .catch((err: unknown) => current && setError(text(err)));
    return () => {
      current = false;
    };
  }, [token, ready]);

  const auth = useMemo(
    () =>
      config && me
        ? {
            config,
            me,
            environment: environment ?? config.default_environment,
            setEnvironment,
            signOut: () => void signOut().catch((err: unknown) => setError(text(err))),
          }
        : null,
    [config, me, environment]
  );

  if (auth && token) return <AuthContext.Provider value={auth}>{children}</AuthContext.Provider>;
  if (!ready || (token && !error)) {
    return (
      <p role="status" className="p-8 text-sm text-gray-400">
        Signing in…
      </p>
    );
  }
  return (
    <SignIn
      config={config}
      error={error}
      onSignIn={async (subject) => {
        setError(null);
        try {
          if (config?.mode === 'oidc') await startSignIn(config, location.pathname);
          else await devSignIn(subject);
        } catch (err) {
          setError(text(err));
        }
      }}
    />
  );
}

function SignIn({
  config,
  error,
  onSignIn,
}: {
  config: AuthConfig | null;
  error: string | null;
  onSignIn: (subject: string) => Promise<void>;
}) {
  const [subject, setSubject] = useState('alice');
  return (
    <main className="min-h-screen bg-gray-950 text-gray-100">
      <form
        className="max-w-md mx-auto pt-16 space-y-4 card"
        onSubmit={(e) => {
          e.preventDefault();
          void onSignIn(subject.trim());
        }}
      >
        <h1 className="text-xl font-bold text-white">Sign in</h1>
        {config?.mode === 'dev' && (
          <>
            <p className="text-sm text-gray-400">
              Local development sign-in with synthetic users. It does not exist in production.
            </p>
            <label className="block text-sm text-gray-300" htmlFor="dev-user">
              Development user
            </label>
            <input
              id="dev-user"
              value={subject}
              onChange={(e) => setSubject(e.target.value)}
              className="w-full bg-gray-900 border border-gray-800 rounded-lg px-3 py-2 text-sm text-gray-100"
            />
          </>
        )}
        {config ? (
          <button type="submit" className="btn-primary px-3 py-1.5">
            {config.mode === 'oidc' ? 'Continue with single sign-on' : 'Sign in'}
          </button>
        ) : (
          <button
            type="button"
            className="btn-primary px-3 py-1.5"
            onClick={() => location.reload()}
          >
            Try again
          </button>
        )}
        {error && (
          <p role="alert" className="text-sm text-red-400">
            {error}
          </p>
        )}
      </form>
    </main>
  );
}
