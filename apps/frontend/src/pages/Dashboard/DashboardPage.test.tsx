import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ApiSpec, Run } from '@/api/client';
import type * as AuthContextModule from '@/components/auth/AuthContext';

const platform = vi.hoisted(() => ({ listRuns: vi.fn(), listApiSpecs: vi.fn() }));
vi.mock('@/api/session', () => ({ platform }));
const signedIn = vi.hoisted(() => ({
  me: { subject: 'priya', tenant_id: 'acme', roles: ['approver', 'developer'] },
}));
vi.mock('@/components/auth/AuthContext', async (original) => ({
  ...(await original<typeof AuthContextModule>()),
  useAuth: () => signedIn,
}));

import { DashboardPage } from './DashboardPage';

function run(id: number, status: Run['status'], requestedBy: string): Run {
  return {
    run_id: `run_${id}`,
    status,
    query: `request ${id}`,
    requested_by: requestedBy,
    created_at: '2026-12-01T00:00:00Z',
    pending_approval:
      status === 'AWAITING_APPROVAL'
        ? {
            step_id: 'call',
            skill_id: 'api.call.write',
            action_hash: 'b'.repeat(64),
            environment: 'sandbox',
            summary: 'POST /x',
          }
        : null,
  } as Run;
}

const card = async (label: string) =>
  within((await screen.findByText(label)).parentElement!).getByRole('definition').textContent;

describe('DashboardPage', () => {
  beforeEach(() => vi.clearAllMocks());

  it('counts what waits for this user, not for others', async () => {
    platform.listRuns.mockResolvedValue([
      run(1, 'AWAITING_APPROVAL', 'alice'),
      run(2, 'AWAITING_APPROVAL', 'priya'), // her own: somebody else decides
      run(3, 'NEEDS_CLARIFICATION', 'alice'),
      run(4, 'COMPLETED', 'alice'),
    ]);
    const specs: ApiSpec[] = [
      { api_id: 'a', title: 'A', version: '1', operations: 4, scope: 'shared' },
      { api_id: 'b', title: 'B', version: '1', operations: 3, scope: 'tenant', active: true },
    ];
    platform.listApiSpecs.mockResolvedValue(specs);
    render(<DashboardPage />, { wrapper: MemoryRouter });
    expect(await card('For you to decide')).toBe('1');
    expect(await card('Your writes awaiting approval')).toBe('1');
    expect(await card('Waiting for your answer')).toBe('0');
    expect(await card('API operations you can use')).toBe('7');
    expect(screen.getByText('request 4')).toBeInTheDocument();
  });

  it('shows an error instead of empty numbers', async () => {
    platform.listRuns.mockRejectedValue(new Error('offline'));
    platform.listApiSpecs.mockResolvedValue([]);
    render(<DashboardPage />, { wrapper: MemoryRouter });
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load the dashboard');
    expect(screen.queryByText('For you to decide')).toBeNull();
  });
});
