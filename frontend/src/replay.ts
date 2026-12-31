/**
 * Room replay: the relay's opt-in history (server/history.py) folded back
 * into what the board looked like at any moment.
 *
 * A room whose .hivelane.toml says `history_hours = 4` keeps up to that many
 * hours of feed events on the relay (in memory only). The replay view sends
 * `history_request`, collects the `history_chunk` frames (decoded through the
 * same E2EDecoder as live frames, so an encrypted room replays readable for
 * whoever holds the key), and folds the events up to the scrubber's time T
 * into lanes, decisions and conflicts.
 *
 * Pure apart from the small chunk bus at the bottom, so the fold is unit
 * tested with `node --test` (tests/unit/replay.test.ts); erasable TypeScript
 * with type-only imports.
 */
import type {
  AgentKind,
  ConflictAlert,
  EditDecision,
  FeedEvent,
  FileChange,
  HistoryChunk,
  HistoryRequest,
  PlanUpdate,
  RoomSettingsUpdate,
} from './types';
import { MAX_LANE_DECISIONS, applyLaneEvent, replaceConflict } from './dashboard/laneReducer.ts';

/** Playback speeds offered by the replay view. */
export const SPEEDS = [1, 10, 60] as const;
export type Speed = (typeof SPEEDS)[number];

/** Decisions shown per lane (shared with the live dashboard). */
export const LANE_DECISIONS = MAX_LANE_DECISIONS;
/** Recent decisions listed under the lanes. */
export const RECENT_DECISIONS = 50;
/** A conflict alert stays "active" this long (dashboard/liveLanes.ts CONFLICT_TTL_SECONDS). */
export const CONFLICT_TTL_SECONDS = 120;

export interface ReplayLane {
  userId: string;
  agent: AgentKind;
  /** False after user_left (and until the next user_joined). */
  online: boolean;
  caption: string | null;
  prompt: string | null;
  intent: string | null;
  changes: FileChange[];
  branch: string;
  /** Latest unexpired plan at T, or null. */
  plan: PlanUpdate | null;
  /** Newest first, one per file, at most LANE_DECISIONS. */
  decisions: EditDecision[];
  /** Time of this lane's latest event at or before T. */
  lastAt: number | null;
}

export interface ReplayState {
  at: number;
  /** Events at or before `at`. */
  applied: number;
  lanes: Record<string, ReplayLane>;
  /** Newest first. */
  decisions: EditDecision[];
  /** Actionable conflict alerts still inside CONFLICT_TTL_SECONDS at T. */
  conflicts: ConflictAlert[];
  settings: RoomSettingsUpdate | null;
  blocks: number;
  warns: number;
}

/** When an event happened (relay clock, seconds), or null if it says nothing. */
export function eventTime(event: FeedEvent): number | null {
  const ts = (event as { timestamp?: unknown }).timestamp;
  return typeof ts === 'number' && Number.isFinite(ts) ? ts : null;
}

/**
 * Events in time order. The relay sends them in broadcast order and stamps
 * the ones without a timestamp; an event that still has none takes the time
 * of the event before it. Stable, so same-time events keep relay order.
 */
export function sortEvents(events: readonly FeedEvent[]): FeedEvent[] {
  let last = Number.NEGATIVE_INFINITY;
  const keyed = events.map((event, index) => {
    const ts = eventTime(event);
    if (ts != null) last = ts;
    return { event, index, ts: ts ?? last };
  });
  keyed.sort((a, b) => a.ts - b.ts || a.index - b.index);
  return keyed.map((k) => k.event);
}

/** First and last event time; null for an empty history. */
export function timeBounds(events: readonly FeedEvent[]): { start: number; end: number } | null {
  let start = Number.POSITIVE_INFINITY;
  let end = Number.NEGATIVE_INFINITY;
  for (const event of events) {
    const ts = eventTime(event);
    if (ts == null) continue;
    if (ts < start) start = ts;
    if (ts > end) end = ts;
  }
  return Number.isFinite(start) ? { start, end } : null;
}

function blankLane(userId: string, agent: AgentKind = 'unknown'): ReplayLane {
  return {
    userId,
    agent,
    online: true,
    caption: null,
    prompt: null,
    intent: null,
    changes: [],
    branch: '',
    plan: null,
    decisions: [],
    lastAt: null,
  };
}

/**
 * The board at time `at`: every event with a time at or before it, applied
 * in order. `events` must already be sorted (sortEvents). Lanes appear with
 * a member's first event in the kept window: someone who joined before the
 * oldest kept event shows up when they first act.
 */
export function foldUntil(events: readonly FeedEvent[], at: number): ReplayState {
  const lanes = new Map<string, ReplayLane>();
  const decisions: EditDecision[] = [];
  let conflicts: ConflictAlert[] = [];
  let settings: RoomSettingsUpdate | null = null;
  let applied = 0;
  let blocks = 0;
  let warns = 0;
  let last = Number.NEGATIVE_INFINITY;

  const lane = (userId: string, agent?: AgentKind): ReplayLane => {
    let found = lanes.get(userId);
    if (!found) {
      found = blankLane(userId, agent);
      lanes.set(userId, found);
    } else if (agent && agent !== 'unknown') {
      found.agent = agent;
    }
    return found;
  };

  for (const event of events) {
    const ts = eventTime(event) ?? last;
    if (ts > at) break;
    last = ts;
    applied += 1;
    switch (event.type) {
      case 'user_joined': {
        const l = lane(event.user_id, event.agent);
        l.online = true;
        l.lastAt = ts;
        break;
      }
      case 'user_left': {
        const l = lane(event.user_id);
        l.online = false;
        l.lastAt = ts;
        conflicts = conflicts.filter((c) => !c.users.includes(event.user_id));
        break;
      }
      case 'activity_update':
      case 'intent_update':
      case 'plan_update':
      case 'pending_update':
      case 'edit_decision': {
        lanes.set(event.user_id, {
          ...applyLaneEvent(lane(event.user_id), event),
          lastAt: ts,
        });
        if (event.type === 'edit_decision') {
          decisions.unshift(event);
          if (decisions.length > RECENT_DECISIONS) decisions.pop();
          if (event.decision === 'block') blocks += 1;
          else warns += 1;
        }
        break;
      }
      case 'conflict_alert':
        conflicts = replaceConflict(conflicts, event);
        break;
      case 'room_settings':
        settings = event;
        break;
      default:
        break;
    }
  }

  const out: Record<string, ReplayLane> = {};
  for (const [id, l] of lanes) {
    out[id] = { ...l, plan: l.plan && l.plan.expires_at > at ? l.plan : null };
  }
  return {
    at,
    applied,
    lanes: out,
    decisions,
    conflicts: conflicts
      .filter((c) => at - c.timestamp <= CONFLICT_TTL_SECONDS)
      .sort((a, b) => b.timestamp - a.timestamp),
    settings,
    blocks,
    warns,
  };
}

/** The scrubber position after `elapsedMs` of playback at `speed`, capped at `end`. */
export function advance(at: number, elapsedMs: number, speed: number, end: number): number {
  return Math.min(end, at + (Math.max(0, elapsedMs) / 1000) * speed);
}

/** "14:03:07" in the viewer's local time. */
export function clockLabel(seconds: number): string {
  const d = new Date(seconds * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** "1h 05m", "4m 10s", "12s". */
export function spanLabel(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
  if (s >= 60) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
  return `${s}s`;
}

// --- history requests, shared by the replay view and the recap ---------------------------

/** The relay answers one history_request per socket per 10 s and drops the rest. */
export const REQUEST_INTERVAL_MS = 10_000;
/** No answer this long after asking: the relay probably predates history. */
export const ANSWER_TIMEOUT_MS = 8_000;
/**
 * Module-level, not per view: the budget is the socket's, and whoever asks
 * next must wait for it or the request is silently lost.
 */
let lastRequestAt = Number.NEGATIVE_INFINITY;
let latestRequest = 0;

/** How long until the relay would answer another request; 0 when it would now. */
export function historyWaitMs(nowMs = Date.now()): number {
  return Math.max(0, lastRequestAt + REQUEST_INTERVAL_MS - nowMs);
}

/** Send a history_request and return its number, for isLatestRequest. */
export function sendHistoryRequest(ws: Pick<WebSocket, 'send'>, since: number, nowMs = Date.now()): number {
  lastRequestAt = nowMs;
  latestRequest += 1;
  const frame: HistoryRequest = { type: 'history_request', since };
  ws.send(JSON.stringify(frame));
  return latestRequest;
}

/**
 * Chunks do not say which request they answer, and every listener hears them
 * all: only the sender of the latest request may take them as its own.
 */
export function isLatestRequest(request: number | null): boolean {
  return request === latestRequest;
}

// --- history chunks, from App's socket to whoever asked ----------------------------------

export interface DecodedChunk {
  events: FeedEvent[];
  done: boolean;
}

type ChunkListener = (chunk: DecodedChunk) => void;
const listeners = new Set<ChunkListener>();
// Decryption is async; one chain keeps chunks delivered in arrival order.
let chain: Promise<void> = Promise.resolve();

/** relayConnection.ts: hand every history_chunk here with its E2EDecoder's decode. */
export function publishHistoryChunk(
  chunk: HistoryChunk,
  decode: (event: FeedEvent) => Promise<FeedEvent>,
): Promise<void> {
  chain = chain
    .then(async () => {
      const events: FeedEvent[] = [];
      for (const event of chunk.events ?? []) {
        try {
          events.push(await decode(event));
        } catch {
          events.push(event);
        }
      }
      for (const listener of listeners) listener({ events, done: chunk.done });
    })
    .catch((err: unknown) => console.warn('replay: could not read a history chunk', err));
  return chain;
}

/** Subscribe to every decoded chunk (see isLatestRequest); returns the unsubscribe. */
export function onHistoryChunk(listener: ChunkListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
