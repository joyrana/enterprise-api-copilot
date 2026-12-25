import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowRight, History, MessageSquare } from 'lucide-react';
import { ApiError, needsDecision, type ApiSpec, type Run } from '@/api/client';
import { platform } from '@/api/session';
import { mayDecide, useAuth } from '@/components/auth/AuthContext';

const RECENT = 100;

const QUICK_ACTIONS = [
  {
    title: 'Start a conversation',
    description: 'Ask in natural language — "List all payment APIs"',
    icon: MessageSquare,
    to: '/chat',
    color: 'text-brand-400',
  },
  {
    title: 'View run history',
    description: 'Every request, its outcome and its timeline',
    icon: History,
    to: '/history',
    color: 'text-purple-400',
  },
];

type Load =
  | { state: 'loading' }
  | { state: 'error'; message: string }
  | { state: 'ready'; runs: Run[]; specs: ApiSpec[] };

/** What waits for the user, and what they can use: from the runs and API descriptions they see. */
export function DashboardPage() {
  const { me } = useAuth();
  const [load, setLoad] = useState<Load>({ state: 'loading' });

  useEffect(() => {
    let current = true;
    Promise.all([platform.listRuns(undefined, RECENT), platform.listApiSpecs()])
      .then(([runs, specs]) => current && setLoad({ state: 'ready', runs, specs }))
      .catch((err: unknown) => {
        const message = err instanceof ApiError ? err.message : 'Could not load the dashboard';
        if (current) setLoad({ state: 'error', message });
      });
    return () => {
      current = false;
    };
  }, []);

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-white">Dashboard</h1>
        <p className="text-gray-400 mt-1">What waits for you, and what you can use.</p>
      </div>

      {load.state === 'loading' && <p className="text-sm text-gray-400">Loading…</p>}
      {load.state === 'error' && (
        <p role="alert" className="card text-sm text-red-300">
          {load.message}
        </p>
      )}
      {load.state === 'ready' && <Overview {...load} me={me} />}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {QUICK_ACTIONS.map(({ title, description, icon: Icon, to, color }) => (
          <Link
            key={to}
            to={to}
            className="card hover:border-gray-600 transition-colors group cursor-pointer"
          >
            <div className="flex items-start gap-4">
              <Icon className={`w-6 h-6 mt-0.5 ${color}`} />
              <div className="flex-1 min-w-0">
                <p className="text-sm font-semibold text-white">{title}</p>
                <p className="text-sm text-gray-400 mt-1">{description}</p>
              </div>
              <ArrowRight className="w-4 h-4 text-gray-600 group-hover:text-gray-400 transition-colors mt-0.5" />
            </div>
          </Link>
        ))}
      </div>
    </div>
  );
}

function Overview({
  runs,
  specs,
  me,
}: {
  runs: Run[];
  specs: ApiSpec[];
  me: ReturnType<typeof useAuth>['me'];
}) {
  const operations = specs
    .filter((s) => s.scope === 'shared' || s.active)
    .reduce((n, s) => n + s.operations, 0);
  const cards = [
    {
      label: 'For you to decide',
      value: runs.filter((r) => needsDecision(r) && mayDecide(me, r.requested_by)).length,
    },
    {
      label: 'Waiting for your answer',
      value: runs.filter((r) => r.status === 'NEEDS_CLARIFICATION' && r.requested_by === me.subject)
        .length,
    },
    {
      label: 'Your writes awaiting approval',
      value: runs.filter((r) => needsDecision(r) && r.requested_by === me.subject).length,
    },
    { label: 'API operations you can use', value: operations },
  ];
  return (
    <>
      <dl className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        {cards.map(({ label, value }) => (
          <div key={label} className="card">
            <dt className="text-xs text-gray-400 uppercase tracking-wider">{label}</dt>
            <dd className="text-3xl font-bold text-white mt-2">{value}</dd>
          </div>
        ))}
      </dl>
      {runs.length === RECENT && (
        <p className="text-xs text-gray-500">Counted in the {RECENT} most recent runs.</p>
      )}
      <section aria-label="Recent runs">
        <h2 className="text-lg font-semibold text-white mb-4">Recent runs</h2>
        {runs.length === 0 ? (
          <p className="card text-sm text-gray-400">No runs yet. Start a conversation below.</p>
        ) : (
          <ul className="card divide-y divide-gray-800">
            {runs.slice(0, 5).map((run) => (
              <li key={run.run_id} className="flex gap-4 py-3 text-sm">
                <span className="flex-1 min-w-0 truncate text-gray-200">{run.query}</span>
                <span className="text-gray-400">
                  {run.status.toLowerCase().replaceAll('_', ' ')}
                </span>
                <time dateTime={run.created_at} className="text-gray-500">
                  {new Date(run.created_at).toLocaleString()}
                </time>
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}
