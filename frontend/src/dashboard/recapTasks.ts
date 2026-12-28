/**
 * What happened to the room's tasks in a stretch of time, for the recap.
 * Read off the tasks as they are now, which the relay sends in full on every
 * join, so unlike edits this needs no room history. The price: a task claimed
 * and given back again leaves no trace.
 */
import type { Task } from '../types.ts';
import { isMine } from './identity.ts';
import { isPlanStep, isReady, isUnlanded, oneLine } from './taskReducer.ts';

export type RecapTaskKind = 'finished' | 'landed' | 'started' | 'cancelled' | 'added';

export interface RecapTask {
  task: Task;
  kind: RecapTaskKind;
  at: number;
}

const KINDS: RecapTaskKind[] = ['finished', 'landed', 'started', 'cancelled', 'added'];

/** When a done task was finished; null when only its landing left a time. */
function finishedAt(task: Task): number | null {
  const note = task.notes.findLast((n) => n.kind === 'done');
  if (note) return note.timestamp;
  return task.landing && task.landed ? null : task.updated_at;
}

/**
 * The latest thing that happened to each task between two moments, finished
 * ones first. Agents' own plan steps are left out: they are a to-do list, and
 * a busy agent ticks off dozens.
 */
export function taskChanges(tasks: Record<string, Task>, from: number, to: number): RecapTask[] {
  const inWindow = (at: number | null | undefined): at is number => at != null && at >= from && at <= to;
  const change = (task: Task): Omit<RecapTask, 'task'> | null => {
    if (task.status === 'done') {
      const at = finishedAt(task);
      if (inWindow(at)) return { kind: 'finished', at };
      if (task.landing && task.landed && inWindow(task.updated_at)) return { kind: 'landed', at: task.updated_at };
    }
    if (task.status === 'cancelled') {
      return inWindow(task.updated_at) ? { kind: 'cancelled', at: task.updated_at } : null;
    }
    if (task.claimer && inWindow(task.claimed_at)) return { kind: 'started', at: task.claimed_at };
    return task.status === 'open' && inWindow(task.created_at) ? { kind: 'added', at: task.created_at } : null;
  };
  return Object.values(tasks)
    .filter((task) => !isPlanStep(task) && !task.draft)
    .flatMap((task) => {
      const found = change(task);
      return found ? [{ task, ...found }] : [];
    })
    .sort((a, b) => KINDS.indexOf(a.kind) - KINDS.indexOf(b.kind) || b.at - a.at);
}

/** Tasks meant for you that became ready to claim in that time, and when. */
export function readyForYou(
  tasks: Record<string, Task>,
  changes: RecapTask[],
  me: string,
): { task: Task; at: number }[] {
  const changedAt = new Map(changes.map((c) => [c.task.task_id, c.at]));
  return Object.values(tasks).flatMap((task) => {
    if (!task.suggested_for || !isMine(task.suggested_for, me) || isPlanStep(task) || !isReady(task, tasks)) return [];
    const times = [task.task_id, ...task.depends_on].flatMap((id) => changedAt.get(id) ?? []);
    return times.length > 0 ? [{ task, at: Math.max(...times) }] : [];
  });
}

function titled(task: Task): string {
  return task.title ? `${task.task_id}: ${oneLine(task.title, 120)}` : task.task_id;
}

export function taskText({ task, kind }: RecapTask, me = ''): string {
  const who = task.claimer && isMine(task.claimer, me) ? 'You' : (task.claimer ?? 'Someone');
  switch (kind) {
    case 'finished':
      return `${who} finished ${titled(task)}`;
    case 'landed':
      return `${titled(task)} landed on the shared branch`;
    case 'started':
      return `${who} started ${titled(task)}`;
    case 'cancelled':
      return `${titled(task)} was cancelled`;
    case 'added':
      return `${titled(task)} was added`;
  }
}

/** Whether a finished task's code has reached the shared branch, if tracked. */
export function landingText({ task, kind }: RecapTask): string {
  if (kind !== 'finished' || !task.landing) return '';
  return isUnlanded(task) ? 'not landed yet' : 'landed';
}
