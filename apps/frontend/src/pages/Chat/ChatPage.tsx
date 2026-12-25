import { useEffect, useRef, useState } from 'react';
import Markdown from 'react-markdown';
import { Send, Loader2, Bot, User, Sparkles } from 'lucide-react';
import { ApiError, type Run } from '@/api/client';
import { describeProgress } from '@/api/sse';
import { getConversationId, platform, setConversationId } from '@/api/session';
import { mayDecide, useAuth } from '@/components/auth/AuthContext';
import { GenUI } from '@/components/genui/GenUI';

type Message =
  | { id: string; role: 'user'; content: string; timestamp: Date }
  | { id: string; role: 'assistant'; content: string; timestamp: Date; run?: Run }
  | { id: string; role: 'error'; content: string; timestamp: Date };

function describeError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 429 && err.retryAfterS) {
      return `The model is busy. Try again in about ${err.retryAfterS}s.`;
    }
    return `${err.code} (HTTP ${err.status}): ${err.message}${err.requestId ? ` — request ${err.requestId}` : ''}`;
  }
  return err instanceof Error ? err.message : 'Unexpected error';
}

/** A stored run as the two messages it was. */
function asMessages(run: Run): Message[] {
  const timestamp = new Date(run.created_at);
  return [
    { id: `${run.run_id}-q`, role: 'user', content: run.query, timestamp },
    { id: `${run.run_id}-a`, role: 'assistant', content: run.message, timestamp, run },
  ];
}

function runBadge(run: Run): string {
  const parts: string[] = [run.status, run.intent ?? 'no intent'];
  if (run.mode === 'agentic' && run.model) {
    parts.push(
      `${run.model.model} · ${run.model.calls} LLM calls · ${(run.elapsed_s ?? 0).toFixed(1)}s`
    );
    if (run.model.failures) parts.push('LLM unavailable');
  } else {
    parts.push('deterministic (no LLM configured)');
  }
  parts.push(run.environment);
  return parts.join(' · ');
}

/**
 * Chat page — sends requests to the platform API (POST /api/v1/runs) and shows the real
 * run outcome: the agent's markdown reply plus the components it chose from the
 * component registry (generative UI). Side-effecting actions stop for approval; the panel
 * shows the exact action and hash, and approving sends that hash back so the server
 * rejects anything changed.
 */
export function ChatPage() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  // Live steps of the run in progress (no bare spinner).
  const [progress, setProgress] = useState<string[]>([]);
  const { me, environment } = useAuth();
  // One conversation per tab: earlier turns give the agent context for follow-ups.
  const conversation = useRef<string | null>(getConversationId());

  useEffect(() => {
    const id = conversation.current;
    if (!id) return;
    let current = true;
    platform
      .getConversation(id)
      .then(({ runs }) => {
        if (!current) return;
        setMessages((prev) => (prev.length ? prev : runs.flatMap(asMessages)));
        const last = runs[runs.length - 1];
        if (last?.status === 'RUNNING') follow(last.run_id).catch(showError);
      })
      .catch((err: unknown) => {
        if (!current) return;
        if (err instanceof ApiError && err.status === 404)
          startOver(); // gone, or not ours
        else showError(err);
      });
    return () => {
      current = false;
    };
    // Once per visit: the conversation in this tab is only loaded, never watched.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const append = (message: Message) => setMessages((prev) => [...prev, message]);
  const stamp = () => `${Date.now()}-${Math.random().toString(16).slice(2)}`;

  const showError = (err: unknown) =>
    append({ id: stamp(), role: 'error', content: describeError(err), timestamp: new Date() });

  const startOver = () => {
    conversation.current = null;
    setConversationId(null);
    setMessages([]);
  };

  const showRun = (run: Run) =>
    append({ id: stamp(), role: 'assistant', content: run.message, timestamp: new Date(), run });

  const follow = async (runId: string) => {
    setIsLoading(true);
    setProgress([]);
    try {
      await platform.streamRun(runId, (event) => {
        const line = describeProgress(event);
        if (line) setProgress((prev) => [...prev, line]);
      });
      const run = await platform.getRun(runId);
      setMessages((prev) => [
        ...prev.filter((m) => !(m.role === 'assistant' && m.run?.run_id === runId)),
        ...asMessages(run).slice(1),
      ]);
    } finally {
      setIsLoading(false);
      setProgress([]);
    }
  };

  const handleSend = async () => {
    const query = input.trim();
    if (!query || isLoading) return;
    append({ id: stamp(), role: 'user', content: query, timestamp: new Date() });
    setInput('');
    setIsLoading(true);
    try {
      if (!conversation.current) {
        conversation.current = (await platform.createConversation()).conversation_id;
        setConversationId(conversation.current);
      }
      setProgress([]);
      const started = await platform.createRunAsync(query, environment, conversation.current);
      if (started.status === 'RUNNING') {
        await follow(started.run_id);
      } else {
        showRun(started); // routed to a run that was waiting for this answer
      }
    } catch (err) {
      append({ id: stamp(), role: 'error', content: describeError(err), timestamp: new Date() });
    } finally {
      setIsLoading(false);
      setProgress([]);
    }
  };

  const decide = async (run: Run, approve: boolean) => {
    if (!run.pending_approval) return;
    setIsLoading(true);
    try {
      const updated = approve
        ? await platform.approveRun(run.run_id, run.pending_approval.action_hash)
        : await platform.rejectRun(run.run_id, 'rejected in web app');
      showRun(updated);
    } catch (err) {
      append({ id: stamp(), role: 'error', content: describeError(err), timestamp: new Date() });
    } finally {
      setIsLoading(false);
    }
  };

  const clarify = async (run: Run, answer: string) => {
    append({ id: stamp(), role: 'user', content: answer, timestamp: new Date() });
    setIsLoading(true);
    try {
      showRun(await platform.clarifyRun(run.run_id, answer));
    } catch (err) {
      append({ id: stamp(), role: 'error', content: describeError(err), timestamp: new Date() });
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="flex flex-col h-[calc(100vh-8rem)] max-w-4xl mx-auto">
      <div className="mb-4 flex items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Chat</h1>
          <p className="text-gray-400 text-sm mt-1">
            Requests run against <strong>{environment}</strong>. Writes always need an approver.
          </p>
        </div>
        {messages.length > 0 && (
          <button
            onClick={startOver}
            disabled={isLoading}
            className="px-3 py-1.5 rounded-lg border border-gray-700 text-sm whitespace-nowrap"
          >
            New conversation
          </button>
        )}
      </div>

      <div className="flex-1 overflow-y-auto space-y-4 mb-4" aria-live="polite">
        {messages.length === 0 && (
          <p className="text-sm text-gray-500">
            Try “Which API refunds a payment?” or “Create a payment of ₹500 for customer
            cust_acm0001”.
          </p>
        )}
        {messages.map((message) => (
          <div
            key={message.id}
            className={`flex gap-3 ${message.role === 'user' ? 'flex-row-reverse' : 'flex-row'}`}
          >
            <div
              className={`w-8 h-8 rounded-full flex items-center justify-center flex-shrink-0 ${
                message.role === 'user'
                  ? 'bg-gray-700'
                  : message.role === 'error'
                    ? 'bg-red-700'
                    : 'bg-brand-600'
              }`}
            >
              {message.role === 'user' ? (
                <User className="w-4 h-4 text-gray-300" />
              ) : (
                <Bot className="w-4 h-4 text-white" />
              )}
            </div>
            <div
              role={message.role === 'error' ? 'alert' : undefined}
              className={`${message.role === 'assistant' ? 'max-w-[90%] min-w-0' : 'max-w-[75%]'} rounded-2xl px-4 py-3 text-sm ${
                message.role === 'user'
                  ? 'bg-brand-600 text-white rounded-tr-sm'
                  : message.role === 'error'
                    ? 'bg-red-950 text-red-200 rounded-tl-sm'
                    : 'bg-gray-800 text-gray-100 rounded-tl-sm'
              }`}
            >
              {message.role === 'assistant' && message.run && (
                <p
                  className="text-xs uppercase tracking-wider text-gray-400 mb-1 flex items-center gap-1"
                  title={message.run.run_id}
                >
                  {message.run.mode === 'agentic' && (
                    <Sparkles className="w-3 h-3 text-brand-500" />
                  )}
                  {runBadge(message.run)}
                </p>
              )}
              {message.role === 'assistant' ? (
                <div className="markdown">
                  <Markdown>{message.content}</Markdown>
                </div>
              ) : (
                <p className="whitespace-pre-wrap">{message.content}</p>
              )}
              {message.role === 'assistant' && message.run && (
                <GenUI
                  run={message.run}
                  busy={isLoading}
                  canDecide={mayDecide(me, message.run.requested_by)}
                  decide={(approve) => message.run && decide(message.run, approve)}
                  clarify={(answer) => message.run && clarify(message.run, answer)}
                />
              )}
              <p className="text-xs opacity-50 mt-1">{message.timestamp.toLocaleTimeString()}</p>
            </div>
          </div>
        ))}

        {isLoading && (
          <div className="flex gap-3" aria-label="Working">
            <div className="w-8 h-8 rounded-full bg-brand-600 flex items-center justify-center">
              <Bot className="w-4 h-4 text-white" />
            </div>
            <div className="bg-gray-800 rounded-2xl rounded-tl-sm px-4 py-3 flex items-center gap-2 text-xs text-gray-400">
              <Loader2 className="w-4 h-4 animate-spin" />
              {progress.length === 0 ? (
                <span>Waiting for the model…</span>
              ) : (
                <ol className="space-y-0.5" aria-label="Run progress">
                  {progress.map((line, i) => (
                    <li key={`${i}-${line}`}>{line}</li>
                  ))}
                </ol>
              )}
            </div>
          </div>
        )}
      </div>

      <div className="flex gap-3 bg-gray-900 rounded-xl border border-gray-800 p-3">
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && !e.shiftKey && handleSend()}
          placeholder='Ask anything — "Which API refunds a payment?"'
          aria-label="Message"
          className="flex-1 bg-transparent text-sm text-gray-100 placeholder-gray-500 outline-none"
          disabled={isLoading}
        />
        <button
          onClick={handleSend}
          disabled={!input.trim() || isLoading}
          className="btn-primary px-3 py-1.5"
          aria-label="Send message"
        >
          <Send className="w-4 h-4" />
        </button>
      </div>
    </div>
  );
}
