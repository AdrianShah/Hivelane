/**
 * The plan's tasks as the Plan view shows them: the ones published with the
 * brief, grouped by the area they cover, each with where it stands and what it
 * depends on. Derived from the task record taskReducer.ts keeps. Pure, so it
 * is unit-tested under node --test.
 */
import type { Task } from '../types.ts';
import { plainText } from './briefReducer.ts';

/**
 * Where a task stands. `done` is finished work that is not on the shared
 * branch yet (when the plan tracks that); `landed` is finished for good.
 */
export type PlanTaskState = 'draft' | 'ready' | 'working' | 'waiting' | 'done' | 'landed' | 'cancelled';

/** In the order work moves through them. */
export const PLAN_STATES: readonly Exclude<PlanTaskState, 'cancelled'>[] = [
  'landed',
  'done',
  'working',
  'ready',
  'waiting',
  'draft',
];

/** One end of a dependency, as a row links to it. */
export interface PlanLink {
  id: string;
  title: string;
  /** null: the room no longer lists it. */
  state: PlanTaskState | null;
  /** Nothing is waiting on it any more. */
  settled: boolean;
  /** It has a row in the Plan view to jump to. */
  listed: boolean;
}

export interface PlanRow {
  task: Task;
  title: string;
  body: string;
  state: PlanTaskState;
  /** What it depends on, in the order the plan named them. */
  after: PlanLink[];
  /** Unfinished tasks that depend on it. */
  unlocks: PlanLink[];
}

export interface PlanArea {
  /** The directory ("api"), or "" for tasks that name none. */
  area: string;
  rows: PlanRow[];
  finished: number;
}

export interface PlanSummary {
  areas: PlanArea[];
  counts: Record<PlanTaskState, number>;
  /** Tasks in the plan, cancelled ones left out. */
  total: number;
  /** Tasks nothing has to wait for any more. */
  finished: number;
}

/**
 * Whether tasks depending on this one may start: cancelled, or done and, when
 * the plan tracks how work lands, on the shared branch. A task the dashboard
 * never saw counts as settled, as it does for the relay once pruned.
 */
export function isSettled(task: Task | undefined): boolean {
  if (!task || task.status === 'cancelled') return true;
  return task.status === 'done' && (!task.landing || !!task.landed);
}

function stateOf(task: Task, byId: Map<string, Task>): PlanTaskState {
  if (task.status === 'cancelled') return 'cancelled';
  if (task.status === 'done') return isSettled(task) ? 'landed' : 'done';
  if (task.status === 'claimed') return 'working';
  if (task.draft) return 'draft';
  return task.depends_on.every((id) => isSettled(byId.get(id))) ? 'ready' : 'waiting';
}

/** Published with a brief, rather than added by hand or an agent's own step. */
function isPlanned(task: Task): boolean {
  return (task.plan_rev ?? 0) > 0 && task.source !== 'agent_plan';
}

function number(task: Task): number {
  return Number(task.task_id.replace(/^\D+/, '')) || 0;
}

function titleOf(task: Task): string {
  return plainText(task.title, 300) || 'Untitled task';
}

/**
 * The plan at a glance. Areas keep the order the plan first names them, so the
 * scaffold comes before what builds on it; tasks without one go last. A task
 * covering several areas sits under its first.
 */
export function planSummary(tasks: Record<string, Task>): PlanSummary {
  // A Map, not the record: depends_on is teammate-written, and looking up
  // "__proto__" in a plain object finds something.
  const byId = new Map(Object.entries(tasks));
  const planned = Object.values(tasks)
    .filter(isPlanned)
    .sort((a, b) => number(a) - number(b));

  const counts: Record<PlanTaskState, number> = {
    draft: 0,
    ready: 0,
    working: 0,
    waiting: 0,
    done: 0,
    landed: 0,
    cancelled: 0,
  };
  const listed = new Set<string>();
  const dependents = new Map<string, Task[]>();
  for (const task of planned) {
    counts[stateOf(task, byId)] += 1;
    if (task.status === 'cancelled') continue;
    listed.add(task.task_id);
    if (task.status === 'done') continue;
    for (const id of new Set(task.depends_on)) {
      const list = dependents.get(id);
      if (list) list.push(task);
      else dependents.set(id, [task]);
    }
  }

  const link = (id: string): PlanLink => {
    const task = byId.get(id);
    return {
      id,
      title: task ? titleOf(task) : '',
      state: task ? stateOf(task, byId) : null,
      settled: isSettled(task),
      listed: listed.has(id),
    };
  };

  const areas = new Map<string, PlanArea>();
  for (const task of planned) {
    if (!listed.has(task.task_id)) continue;
    const area = task.areas?.[0] ?? '';
    const group = areas.get(area) ?? { area, rows: [], finished: 0 };
    areas.set(area, group);
    group.rows.push({
      task,
      title: titleOf(task),
      body: plainText(task.body, 4000),
      state: stateOf(task, byId),
      after: [...new Set(task.depends_on)].map(link),
      unlocks: (dependents.get(task.task_id) ?? []).map((t) => link(t.task_id)),
    });
    if (isSettled(task)) group.finished += 1;
  }

  const groups = [...areas.values()];
  return {
    areas: [...groups.filter((g) => g.area), ...groups.filter((g) => !g.area)],
    counts,
    total: planned.length - counts.cancelled,
    finished: counts.landed,
  };
}
