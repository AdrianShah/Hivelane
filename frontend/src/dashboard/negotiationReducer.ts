/**
 * Agent-to-agent negotiation threads as the dashboard holds them:
 * negotiation_update frames folded newest-wins into a record keyed by
 * thread_id, plus the labels the v3 Requests panel shows. Pure, so it is
 * unit-tested under node --test.
 */
import type { NegotiationThread, NegotiationUpdate } from '../types.ts';
import { isSafeKey, withEntry } from '../safeKey.ts';

/** Threads kept (the relay keeps at most 256 per room, closed ones briefly). */
export const MAX_TRACKED_THREADS = 100;

export function applyNegotiationEvent(
  prev: Record<string, NegotiationThread>,
  event: NegotiationUpdate,
): Record<string, NegotiationThread> {
  const thread = event.thread;
  if (!thread || typeof thread.thread_id !== 'string' || !isSafeKey(thread.thread_id)) return prev;
  const held = prev[thread.thread_id];
  if (held && held.updated_at > thread.updated_at) return prev;
  const next = withEntry(prev, thread.thread_id, thread);
  const keys = Object.keys(next);
  if (keys.length <= MAX_TRACKED_THREADS) return next;
  const byAge = [...keys].sort((a, b) => next[a].updated_at - next[b].updated_at);
  const closed = byAge.filter((k) => next[k].state !== 'open');
  const drop = new Set((closed.length ? closed : byAge).slice(0, keys.length - MAX_TRACKED_THREADS));
  return Object.fromEntries(keys.filter((k) => !drop.has(k)).map((k) => [k, next[k]]));
}

/** The state as of now: an open thread past its expiry reads as expired. */
export function threadState(thread: NegotiationThread, nowSeconds: number): string {
  if (thread.state === 'open') return nowSeconds >= thread.expires_at ? 'expired' : 'open';
  if (thread.state === 'answered') return thread.outcome === 'yielded' ? 'yielded' : 'replied';
  return thread.state;
}

/** Open threads first, then the most recently changed. */
export function threadList(
  threads: Record<string, NegotiationThread>,
  nowSeconds: number,
  limit = 8,
): NegotiationThread[] {
  return Object.values(threads)
    .sort((a, b) => {
      const open = (t: NegotiationThread) => (threadState(t, nowSeconds) === 'open' ? 0 : 1);
      return open(a) - open(b) || b.updated_at - a.updated_at;
    })
    .slice(0, limit);
}

/** "ben → ana · net/client.py (connect)" */
export function threadHeadline(thread: NegotiationThread): string {
  const symbols = (thread.symbols ?? []).filter((s) => !s.startsWith('h:')).slice(0, 3);
  const where = symbols.length ? `${thread.file_path} (${symbols.join(', ')})` : thread.file_path;
  return `${thread.from_user} → ${thread.to_user} · ${where}`;
}

/** The activity-rail line for a thread that just changed. */
export function threadActivity(thread: NegotiationThread, nowSeconds: number): string {
  const state = threadState(thread, nowSeconds);
  if (state === 'open') return `${thread.from_user} asked ${thread.to_user} about ${thread.file_path}`;
  if (state === 'yielded') return `${thread.to_user} yielded ${thread.file_path} to ${thread.from_user}`;
  if (state === 'replied') return `${thread.to_user} answered ${thread.from_user} about ${thread.file_path}`;
  if (state === 'cancelled') return `${thread.from_user} withdrew a request about ${thread.file_path}`;
  if (state === 'undelivered') return `${thread.from_user}'s request to ${thread.to_user} was not delivered`;
  return `${thread.from_user}'s request to ${thread.to_user} expired`;
}
