import { describe, expect, it } from 'vitest';
import { mayDecide } from '@/components/auth/AuthContext';
import { followEventStream, StreamRefusedError } from './sse.ts';
import { safeReturnPath } from './auth.ts';

describe('return path after sign-in', () => {
  it.each([
    'https://evil.example',
    '//evil.example',
    '/\\evil.example',
    '',
    null,
    '/auth/callback',
  ])('refuses %s', (value) => expect(safeReturnPath(value)).toBe('/chat'));
  it('keeps paths of this app', () => expect(safeReturnPath('/history?x=1')).toBe('/history?x=1'));
});

describe('mayDecide', () => {
  const me = (subject: string, ...roles: string[]) => ({ subject, tenant_id: 't', roles });
  it('needs the role and a different requester', () => {
    expect(mayDecide(me('priya', 'approver'), 'alice')).toBe(true);
    expect(mayDecide(me('root', 'admin'), 'root')).toBe(false);
    expect(mayDecide(me('bob', 'developer'), 'alice')).toBe(false);
  });
});

describe('followEventStream', () => {
  const event = (id: number, kind: string) =>
    `id: ${id}\nevent: ${kind}\ndata: {"kind":"${kind}","detail":{}}\n\n`;

  it('reconnects after the last event until the run has a status', async () => {
    const seen: (string | null)[] = [];
    const bodies = [event(1, 'created') + event(2, 'intent'), null, event(3, 'status')];
    const fetchImpl = (async (_url: unknown, init?: RequestInit) => {
      seen.push(new Headers(init?.headers).get('Last-Event-ID'));
      const body = bodies.shift();
      if (body === null) throw new TypeError('network changed');
      return new Response(body);
    }) as typeof fetch;
    const kinds: string[] = [];
    await followEventStream(
      '/e',
      () => ({}),
      (e) => kinds.push(e.kind),
      {
        fetchImpl,
        retryDelayMs: 1,
      }
    );
    expect(kinds).toEqual(['created', 'intent', 'status']);
    expect(seen).toEqual([null, '2', '2']);
  });

  it('does not retry when the server refuses', async () => {
    let calls = 0;
    const fetchImpl = (async () => {
      calls += 1;
      return new Response('', { status: 404 });
    }) as typeof fetch;
    await expect(
      followEventStream(
        '/e',
        () => ({}),
        () => undefined,
        { fetchImpl, retryDelayMs: 1 }
      )
    ).rejects.toBeInstanceOf(StreamRefusedError);
    expect(calls).toBe(1);
  });
});
