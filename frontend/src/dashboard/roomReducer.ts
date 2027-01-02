/**
 * What the room contains, as this dashboard sees it: every feed frame the
 * relay sends folded into one state. How the dashboard got in (connected,
 * waiting for approval, owner) is accessReducer.ts; what happened over the
 * session is sessionLog.ts.
 *
 * Each kind of frame has its own rules in a module of its own (laneReducer.ts,
 * taskReducer.ts, ...); this one says which parts of the state a frame touches.
 * Pure: the time comes with the action, so it is unit-tested under node --test
 * (tests/unit/room-reducer.test.ts).
 */
import type {
  Brief,
  ConflictAlert,
  DecisionScope,
  FeedEvent,
  MergeOrder,
  NegotiationThread,
  RoomSettingsUpdate,
  Task,
} from '../types';
import type { ActivityItem } from '../v3/model';
import { applyFeedbackUpdate, decisionScope, type FeedbackMap, type Vote } from '../detection.ts';
import { withEntry } from '../safeKey.ts';
import { applyBriefEvent } from './briefReducer.ts';
import type { Clock } from './clock.ts';
import { applyExplorationUpdate, type ExplorationCounters } from './exploration.ts';
import { applyLaneEvent, conflictKey, isActionableConflict } from './laneReducer.ts';
import { applyLedgerUpdate, type LedgerMap } from './ledger.ts';
import {
  BLANK_ENTRY,
  keepPresent,
  laneJoined,
  laneLeft,
  pruneExpired,
  pruneLaneDecisions,
  pruneOfflineLanes,
  upsertConflict,
  type Lanes,
} from './liveLanes.ts';
import { applyNegotiationEvent, threadActivity } from './negotiationReducer.ts';
import { patch } from './patch.ts';
import { applyBriefReply } from './planControl.ts';
import { applyTaskEvent } from './taskReducer.ts';

/** Per-decision bookkeeping kept for this session (scopes, vote tallies). */
const MAX_TRACKED_DECISIONS = 500;
/** Room events kept for the activity rail. */
const MAX_ACTIVITY = 40;
/** Conflicts kept for the Conflicts view after their alerts expired. */
const MAX_CONFLICT_HISTORY = 20;

export interface RoomState {
  users: Lanes;
  conflicts: ConflictAlert[];
  conflictHistory: ConflictAlert[];
  /** The room's task list (task_update frames; read-only here). */
  tasks: Record<string, Task>;
  /** What the team is building (brief_update frames); null when there is no plan. */
  brief: Brief | null;
  /** The relay's suggested landing order for unpushed work (mergeOrder.ts). */
  mergeOrder: MergeOrder | null;
  /** Members' shared exploration counters (exploration.ts). */
  explorationCounters: ExplorationCounters;
  /** Agent-to-agent negotiation threads (negotiation_update frames). */
  negotiations: Record<string, NegotiationThread>;
  /** Conflict windows the relay enforces here; null until its catch-up arrives. */
  roomSettings: RoomSettingsUpdate | null;
  requireApproval: boolean | null;
  /** Detection-quality bookkeeping for decisions seen this session. */
  decisionScopes: Record<string, DecisionScope>;
  feedback: FeedbackMap;
  myVotes: Record<string, Vote>;
  /** Members' outcome ledgers (outcome_ledger_update, ledger.ts). */
  ledgers: LedgerMap;
  /** When a member's hold was released, or it was told to wait (relay seconds). */
  releasedAt: Record<string, number>;
  queuedAt: Record<string, number>;
  activity: ActivityItem[];
}

export type RoomAction =
  /** One decoded frame; `live` when it is news rather than stored catch-up. */
  | { type: 'event'; event: FeedEvent; live: boolean; clock: Clock }
  /** The relay started to replay the room to this connection. */
  | { type: 'catch_up' }
  /** It has announced everyone who is connected now. */
  | { type: 'roster'; present: ReadonlySet<string>; clock: Clock }
  | { type: 'brief_reply'; brief: Brief | null | undefined }
  | { type: 'merge_order'; order: MergeOrder }
  | { type: 'prune'; clock: Clock }
  | { type: 'released'; userId: string; clock: Clock }
  | { type: 'dismiss_conflict'; key: string }
  | { type: 'vote'; decisionId: string; vote: Vote }
  /** This connection is over for good; the next one replays the room. */
  | { type: 'reset' };

export function createRoomState(): RoomState {
  return {
    users: {},
    conflicts: [],
    conflictHistory: [],
    tasks: {},
    brief: null,
    mergeOrder: null,
    explorationCounters: {},
    negotiations: {},
    roomSettings: null,
    requireApproval: null,
    decisionScopes: {},
    feedback: {},
    myVotes: {},
    ledgers: {},
    releasedAt: {},
    queuedAt: {},
    activity: [],
  };
}

/** The newest `max` keys of a record (insertion order), or `prev` when within bounds. */
function capRecord<T>(prev: Record<string, T>, max: number): Record<string, T> {
  const keys = Object.keys(prev);
  if (keys.length <= max) return prev;
  return Object.fromEntries(keys.slice(keys.length - max).map((k) => [k, prev[k]]));
}

/** Newest first. After a reconnect the relay sends its open and recent requests
 * again: what is listed already is not listed twice, and what was missed goes
 * where its time puts it, so it cannot push newer entries off the list. */
function addActivity(prev: ActivityItem[], kind: ActivityItem['kind'], text: string, timestamp: number): ActivityItem[] {
  const id = `${kind}:${timestamp}:${text}`;
  if (prev.some((item) => item.id === id)) return prev;
  const older = prev.findIndex((item) => item.timestamp <= timestamp);
  const at = older === -1 ? prev.length : older;
  if (at >= MAX_ACTIVITY) return prev;
  return [...prev.slice(0, at), { id, kind, text, timestamp }, ...prev.slice(at)].slice(0, MAX_ACTIVITY);
}

/** `state` after one decoded feed frame. */
export function applyRoomEvent(state: RoomState, item: FeedEvent, live: boolean, clock: Clock): RoomState {
  switch (item.type) {
    case 'user_joined':
      return patch(state, {
        users: laneJoined(state.users, item),
        activity: live
          ? addActivity(state.activity, 'join', `${item.user_id} joined`, clock.relaySeconds)
          : state.activity,
      });

    case 'user_left':
      return patch(state, {
        users: laneLeft(state.users, item.user_id, clock.localMs),
        conflicts: state.conflicts.filter((c) => !c.users.includes(item.user_id)),
        activity: addActivity(state.activity, 'leave', `${item.user_id} left`, clock.relaySeconds),
      });

    case 'decision_feedback_update':
      return patch(state, { feedback: capRecord(applyFeedbackUpdate(state.feedback, item), MAX_TRACKED_DECISIONS) });

    case 'outcome_ledger_update':
      return patch(state, { ledgers: applyLedgerUpdate(state.ledgers, item) });

    case 'activity_update':
    case 'intent_update':
    case 'plan_update':
    case 'edit_decision': {
      let { decisionScopes } = state;
      if (item.type === 'edit_decision' && item.decision_id) {
        const id = item.decision_id;
        const scope = decisionScope(item);
        if (decisionScopes[id] !== scope) {
          decisionScopes = capRecord(withEntry(decisionScopes, id, scope), MAX_TRACKED_DECISIONS);
        }
      }
      // laneReducer.ts: the same rules the replay fold uses.
      const next = applyLaneEvent(state.users[item.user_id] ?? BLANK_ENTRY, item);
      const lane = item.type === 'activity_update' ? { ...next, timestamp: item.timestamp } : next;
      return patch(state, { decisionScopes, users: withEntry(state.users, item.user_id, lane) });
    }

    case 'pending_update': {
      // Unpushed work (laneReducer.ts). A report the relay kept for a
      // member who has left opens their lane greyed out, so the work
      // they still have to push stays visible.
      const prior = state.users[item.user_id];
      const base = prior ?? (item.online === false ? { ...BLANK_ENTRY, offlineSince: clock.localMs } : BLANK_ENTRY);
      if (!prior && item.files.length === 0) return state;
      return patch(state, { users: withEntry(state.users, item.user_id, applyLaneEvent(base, item)) });
    }

    case 'room_settings':
      return patch(state, { roomSettings: item });

    case 'room_policy_update':
      return patch(state, { requireApproval: item.require_approval });

    case 'task_update':
      return patch(state, { tasks: applyTaskEvent(state.tasks, item) });

    case 'brief_update':
      return patch(state, { brief: applyBriefEvent(state.brief, item) });

    case 'exploration_update':
      return patch(state, { explorationCounters: applyExplorationUpdate(state.explorationCounters, item) });

    case 'negotiation_update':
      if (!item.thread) return state;
      return patch(state, {
        negotiations: applyNegotiationEvent(state.negotiations, item),
        activity: addActivity(
          state.activity,
          'request',
          threadActivity(item.thread, clock.localMs / 1000),
          item.thread.updated_at,
        ),
      });

    case 'conflict_alert': {
      const conflicts = upsertConflict(state.conflicts, item, clock.relaySeconds);
      if (!isActionableConflict(item)) return patch(state, { conflicts });
      const without = state.conflictHistory.filter((c) => conflictKey(c) !== conflictKey(item));
      return patch(state, { conflicts, conflictHistory: [item, ...without].slice(0, MAX_CONFLICT_HISTORY) });
    }

    case 'hold_released':
      return patch(state, {
        releasedAt: withEntry(state.releasedAt, item.user_id, item.timestamp),
        activity: addActivity(
          state.activity,
          'release',
          `${item.user_id}'s hold on ${item.file_path} was released`,
          item.timestamp,
        ),
      });

    case 'queue_reordered': {
      let queuedAt = state.queuedAt;
      for (const waiting of item.waiting) queuedAt = withEntry(queuedAt, waiting, item.timestamp);
      return patch(state, {
        releasedAt: withEntry(state.releasedAt, item.first_user_id, item.timestamp),
        queuedAt,
        activity: addActivity(
          state.activity,
          'reorder',
          `${item.first_user_id} goes first on ${item.file_path}${item.waiting.length ? `; ${item.waiting.join(', ')} waits` : ''}`,
          item.timestamp,
        ),
      });
    }

    case 'nudged':
      return patch(state, {
        activity: addActivity(
          state.activity,
          'ping',
          `${item.user_id} was pinged${item.delivered ? '' : ' (not connected)'}${item.text ? `: ${item.text}` : ''}`,
          item.timestamp,
        ),
      });

    default:
      // A frame type this build does not know.
      return state;
  }
}

export function reduceRoom(state: RoomState, action: RoomAction): RoomState {
  switch (action.type) {
    case 'event':
      return applyRoomEvent(state, action.event, action.live, action.clock);
    case 'catch_up':
      // The catch-up brings the brief again if the room still has one: a
      // plan cleared while this socket was down must not stay on screen.
      return patch(state, { brief: null });
    case 'roster': {
      const conflicts = state.conflicts.filter((c) => c.users.every((u) => action.present.has(u)));
      return patch(state, {
        users: keepPresent(state.users, action.present, action.clock.localMs),
        conflicts: conflicts.length === state.conflicts.length ? state.conflicts : conflicts,
      });
    }
    case 'brief_reply':
      return patch(state, { brief: applyBriefReply(state.brief, action.brief) });
    case 'merge_order':
      return patch(state, { mergeOrder: action.order });
    case 'prune':
      return patch(state, {
        conflicts: pruneExpired(state.conflicts, action.clock.relaySeconds),
        users: pruneOfflineLanes(pruneLaneDecisions(state.users, action.clock.relaySeconds), action.clock.localMs),
      });
    case 'released':
      return patch(state, { releasedAt: withEntry(state.releasedAt, action.userId, action.clock.relaySeconds) });
    case 'dismiss_conflict':
      return patch(state, { conflicts: state.conflicts.filter((c) => conflictKey(c) !== action.key) });
    case 'vote':
      return patch(state, {
        myVotes: capRecord({ ...state.myVotes, [action.decisionId]: action.vote }, MAX_TRACKED_DECISIONS),
      });
    case 'reset':
      // Exploration counters and ledgers are running totals per member, which
      // the next catch-up replaces; everything else is replayed from nothing.
      return {
        ...createRoomState(),
        explorationCounters: state.explorationCounters,
        ledgers: state.ledgers,
      };
  }
}
