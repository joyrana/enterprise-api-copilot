import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import type * as Client from '@/api/client';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const platform = vi.hoisted(() => ({ authConfig: vi.fn(), me: vi.fn(), devToken: vi.fn() }));
vi.mock('@/api/client', async (original) => ({
  ...(await original<typeof Client>()),
  createClient: () => platform,
}));
const signinRedirect = vi.hoisted(() => vi.fn());
vi.mock('oidc-client-ts', () => ({
  WebStorageStateStore: class {},
  UserManager: class {
    events = { addUserLoaded: vi.fn(), addAccessTokenExpired: vi.fn(), addUserSignedOut: vi.fn() };
    signinRedirect = signinRedirect;
    getUser = () => Promise.resolve(null);
  },
}));

const base = { environments: ['sandbox', 'staging'], default_environment: 'sandbox' };

async function gate() {
  vi.resetModules(); // the sign-in configuration is loaded once per page
  const { AuthGate } = await import('./AuthGate');
  render(
    <MemoryRouter initialEntries={['/history']}>
      <AuthGate>
        <p>the app</p>
      </AuthGate>
    </MemoryRouter>
  );
}

describe('AuthGate', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
  });

  it('signs a development user in', async () => {
    platform.authConfig.mockResolvedValue({ mode: 'dev', ...base });
    platform.devToken.mockResolvedValue({ access_token: 'tok' });
    platform.me.mockResolvedValue({ subject: 'alice', tenant_id: 'acme', roles: ['developer'] });
    await gate();
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('the app')).toBeInTheDocument();
    expect(platform.devToken).toHaveBeenCalledWith('alice');
  });

  it('sends the user to the identity provider and never asks for a name itself', async () => {
    platform.authConfig.mockResolvedValue({
      mode: 'oidc',
      issuer: 'https://idp.example.com',
      web_client_id: 'web',
      ...base,
    });
    await gate();
    expect(screen.queryByText('the app')).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: /single sign-on/ }));
    expect(screen.queryByLabelText('Development user')).toBeNull();
    await vi.waitFor(() => expect(signinRedirect).toHaveBeenCalledWith({ state: '/history' }));
  });

  it('says so when the platform cannot be reached', async () => {
    platform.authConfig.mockRejectedValue(new Error('network down'));
    await gate();
    expect(await screen.findByRole('alert')).toHaveTextContent('network down');
  });
});
