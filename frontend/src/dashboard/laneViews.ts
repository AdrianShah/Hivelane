/**
 * The lanes as the v3 views show them, and the edits Hivelane is holding right
 * now, from the room's state and the session log.
 *
 * Pure, so it is unit-tested under node --test (tests/unit/lane-views.test.ts);
 * useLaneViews.ts memoises it.
 */
import type { ConflictAlert, Task } from '../types';
import type { HeldEdit, LaneView } from '../v3/model';
import type { LaneDerived } from './laneFacts.ts';
import { pendingFiles, pendingTruncated } from './laneReducer.ts';
import { laneState } from './laneState.ts';
import type { Lanes } from './liveLanes.ts';
import { personColor } from './people.ts';
import { lastDecisionFor, type SessionLog } from './sessionLog.ts';
import { claimedBy, laneProgress } from './taskReducer.ts';

/** Everyone named in a conflict that still shows. */
export function usersInConflict(conflicts: readonly ConflictAlert[]): Set<string> {
  const ids = new Set<string>();
  for (const c of conflicts) for (const u of c.users) ids.add(u);
  return ids;
}

/** Tasks each member holds, for the claimed-task line on its lane card. */
export function claimedTasks(tasks: Record<string, Task>): Record<string, Task[]> {
  const out: Record<string, Task[]> = {};
  for (const task of Object.values(tasks)) {
    if (task.status === 'claimed' && task.claimer && !out[task.claimer]) {
      out[task.claimer] = claimedBy(tasks, task.claimer);
    }
  }
  return out;
}

export interface LaneViewInput {
  userIds: readonly string[];
  users: Lanes;
  log: SessionLog;
  /** deriveLane's answer per lane. */
  laneDerived: Record<string, LaneDerived>;
  releasedAt: Record<string, number>;
  queuedAt: Record<string, number>;
  conflictedUsers: ReadonlySet<string>;
  tasks: Record<string, Task>;
  tasksByClaimer: Record<string, Task[]>;
  nowSeconds: number;
}

export function buildLaneViews({
  userIds,
  users,
  log,
  laneDerived,
  releasedAt,
  queuedAt,
  conflictedUsers,
  tasks,
  tasksByClaimer,
  nowSeconds,
}: LaneViewInput): { lanes: LaneView[]; held: HeldEdit[] } {
  const touchTimes = new Map<string, number[]>();
  const lastFile = new Map<string, string>();
  for (const touch of log.touches) {
    const list = touchTimes.get(touch.user_id) ?? [];
    list.push(touch.timestamp);
    touchTimes.set(touch.user_id, list);
    lastFile.set(touch.user_id, touch.file_path);
  }
  const heldOut: HeldEdit[] = [];
  const out: LaneView[] = userIds.map((id) => {
    const entry = users[id];
    const derived = laneDerived[id];
    const decision = lastDecisionFor(log, id) ?? entry.decisions[0] ?? null;
    const state = laneState({
      status: derived.status,
      lastDecision: decision,
      releasedAt: releasedAt[id] ?? null,
      queuedAt: queuedAt[id] ?? null,
      inConflict: conflictedUsers.has(id),
      nowSeconds,
    });
    if ((state === 'blocked' || state === 'waiting') && decision?.decision === 'block' && decision.decision_id) {
      heldOut.push({
        decision_id: decision.decision_id,
        user_id: id,
        file_path: decision.file_path,
        others: decision.others,
        timestamp: decision.timestamp,
        queue_position: decision.queue_position ?? 0,
        reason: decision.reason,
      });
    }
    return {
      id,
      agent: entry.agent,
      state,
      color: personColor(id),
      intent: entry.intent,
      caption: entry.caption,
      prompt: entry.prompt,
      changes: entry.changes,
      decisions: entry.decisions,
      plan: entry.plan,
      pendingFiles: pendingFiles(entry),
      pendingTruncated: pendingTruncated(entry),
      branch: entry.branch,
      parent: entry.parent,
      subagentType: entry.subagentType,
      worktree: entry.worktree,
      offlineSince: entry.offlineSince,
      derived,
      editTimes: touchTimes.get(id) ?? [],
      currentFile: lastFile.get(id) ?? entry.changes[0]?.file_path ?? null,
      inConflict: conflictedUsers.has(id),
      claimedTasks: tasksByClaimer[id] ?? [],
      planProgress: laneProgress(tasks, id),
    };
  });
  return { lanes: out, held: heldOut.sort((a, b) => b.timestamp - a.timestamp) };
}
