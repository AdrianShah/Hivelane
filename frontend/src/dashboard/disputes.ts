/**
 * What the Conflicts page lists: every held edit and every pair of people whose
 * edits overlap, each with what is known about it. Pure, so it is unit-tested
 * under node --test (tests/unit/disputes.test.ts).
 */
import type { ConflictAlert } from '../types';
import type { HeldEdit, V3Model } from '../v3/model';
import { conflictKey } from './laneReducer.ts';

export interface Dispute {
  key: string;
  file_path: string;
  users: string[];
  timestamp: number;
  verdict: string;
  explanation: string;
  held: HeldEdit | null;
  /** The live alerts this stands for; hiding it hides them. */
  alerts: ConflictAlert[];
}

/** Whether an alert is about this hold: the held person and someone they wait for. */
function covers(held: HeldEdit, users: string[], alert: ConflictAlert): boolean {
  return (
    alert.file_path === held.file_path &&
    alert.users.includes(held.user_id) &&
    alert.users.every((user) => users.includes(user))
  );
}

/** Held edits first, then the overlaps no hold covers; newest first. One file
 * can have several: each is settled on its own. */
export function disputes({ held, conflicts }: Pick<V3Model, 'held' | 'conflicts'>): Dispute[] {
  const holds = held.map((h) => {
    const users = [h.user_id, ...h.others.filter((u) => u !== h.user_id)];
    return {
      key: `held:${h.decision_id}`,
      file_path: h.file_path,
      users,
      timestamp: h.timestamp,
      verdict: 'held',
      explanation: h.reason,
      held: h,
      alerts: conflicts.filter((alert) => covers(h, users, alert)),
    };
  });
  const covered = new Set(holds.flatMap((d) => d.alerts));
  const overlaps = conflicts
    .filter((alert) => !covered.has(alert))
    .map((alert) => ({
      key: conflictKey(alert),
      file_path: alert.file_path,
      users: alert.users,
      timestamp: alert.timestamp,
      verdict: alert.verdict,
      explanation: alert.explanation,
      held: null,
      alerts: [alert],
    }));
  const newestFirst = (a: Dispute, b: Dispute) => b.timestamp - a.timestamp;
  return [...holds.sort(newestFirst), ...overlaps.sort(newestFirst)];
}

/** How many files the list is about. */
export function contestedFiles(list: readonly Dispute[]): number {
  return new Set(list.map((d) => d.file_path)).size;
}
