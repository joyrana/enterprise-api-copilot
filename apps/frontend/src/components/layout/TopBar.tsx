import { LogOut } from 'lucide-react';
import { useAuth } from '@/components/auth/AuthContext';

export function TopBar() {
  const { config, me, environment, setEnvironment, signOut } = useAuth();
  return (
    <header className="h-14 bg-gray-900 border-b border-gray-800 flex items-center justify-between px-6">
      <label className="flex items-center gap-2 text-xs text-gray-400">
        Environment
        <select
          value={environment}
          onChange={(e) => setEnvironment(e.target.value)}
          className="bg-gray-800 border border-gray-700 text-gray-200 rounded-lg px-2 py-1"
        >
          {config.environments.map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
      </label>
      <div className="flex items-center gap-4 text-xs text-gray-400">
        <span title={me.roles.join(', ')}>
          {me.subject} · {me.tenant_id}
        </span>
        <button onClick={signOut} className="flex items-center gap-1 hover:text-gray-100">
          <LogOut className="w-4 h-4" /> Sign out
        </button>
      </div>
    </header>
  );
}
