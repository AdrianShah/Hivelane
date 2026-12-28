/**
 * The room's task list as the dashboard holds it: task_update frames folded
 * into a record keyed by task_id, plus the derived groupings the Tasks view
 * and the lane cards show. Pure, so it is unit-tested under node --test.
 */
import type { Task, TaskUpdate } from '../types.ts';
import { isSafeKey, withEntry } from '../safeKey.ts';

/** Tasks kept on the dashboard (the relay keeps at most 250 per room). */
export const MAX_TRACKED_TASKS = 300;

/**
 * Fold one task_update. A snapshot older than the one held is ignored: feed
 * events queued before this dashboard joined can arrive after its catch-up.
 */
export function applyTaskEvent(
  prev: Record<string, Task>,
  event: TaskUpdate,
): Record<string, Task> {
  const task = event.task;
  if (!task || typeof task.task_id !== 'string' || !isSafeKey(task.task_id)) return prev;
  const held = prev[task.task_id];
  if (held && held.updated_at > task.updated_at) return prev;
  const next = withEntry(prev, task.task_id, task);
  const keys = Object.keys(next);
  if (keys.length <= MAX_TRACKED_TASKS) return next;
  // Drop the oldest settled tasks first, then the oldest of any kind. A done
  // task still waiting to land is kept: without it, what depends on it would
  // look ready.
  const closed = keys.filter((k) => isSettled(next[k]));
  const drop = new Set((closed.length ? closed : keys).slice(0, keys.length - MAX_TRACKED_TASKS));
  return Object.fromEntries(keys.filter((k) => !drop.has(k)).map((k) => [k, next[k]]));
}

/** Finished, but its code is not on the shared branch yet. Only for tasks
 * whose landing is tracked: with landing '' done is the end of it. */
export function isUnlanded(task: Task): boolean {
  return task.status === 'done' && !!task.landing && !task.landed;
}

/** Nothing that depends on it has to wait any longer: cancelled, or done and
 * (where landing is tracked) landed. */
export function isSettled(task: Task): boolean {
  return isClosed(task) && !isUnlanded(task);
}

/** The dependencies still holding a task up, in the order it lists them. One
 * the dashboard never saw is treated as settled, as the relay does once it
 * has pruned it. */
export function blockers(task: Task, tasks: Record<string, Task>): Task[] {
  return task.depends_on
    .map((id) => (Object.hasOwn(tasks, id) ? tasks[id] : undefined))
    .filter((dep): dep is Task => !!dep && !isSettled(dep));
}

/**
 * Whether a task can be claimed now: open, not a draft, and every dependency
 * settled. The relay decides this for real (server/tasks.py is_ready); every
 * view that says "ready" must use this function so they all agree with it.
 */
export function isReady(task: Task, tasks: Record<string, Task>): boolean {
  return task.status === 'open' && !task.draft && blockers(task, tasks).length === 0;
}

function joinWords(parts: string[]): string {
  if (parts.length < 2) return parts.join('');
  return `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
}

/** What a task is waiting for, in plain words; '' when it waits for nothing. */
export function waitingFor(task: Task, tasks: Record<string, Task>): string {
  if (isUnlanded(task)) {
    return task.landing === 'pr'
      ? 'done, waiting for its pull request to merge'
      : 'done, waiting for its commits to reach the shared branch';
  }
  if (task.status !== 'open') return '';
  if (task.draft) return 'draft, waiting for someone to start the plan';
  const held = blockers(task, tasks);
  if (!held.length) return '';
  const ids = (list: Task[]) => joinWords(list.map((t) => t.task_id));
  const toLand = held.filter(isUnlanded);
  const toFinishAndLand = held.filter((t) => !isUnlanded(t) && t.landing);
  const toFinish = held.filter((t) => !isUnlanded(t) && !t.landing);
  const parts: string[] = [];
  if (toLand.length) parts.push(`${ids(toLand)} to land`);
  if (toFinishAndLand.length) parts.push(`${ids(toFinishAndLand)} to be finished and land`);
  if (toFinish.length) parts.push(`${ids(toFinish)} to be finished`);
  return `waiting for ${parts.join(', and ')}`;
}

/**
 * Whether anyone in the room uses what came with team plans. Relays send the
 * new fields empty on every task, so only a value counts. The view keeps its
 * older, shorter wording until this is true.
 */
export function usesPlanDetails(tasks: Record<string, Task>): boolean {
  return Object.values(tasks).some(
    (t) => !!(t.draft || t.landing || t.areas?.length || t.check || t.plan_rev || t.pr || t.issue),
  );
}

export interface TaskGroups {
  ready: Task[];
  waiting: Task[];
  claimed: Task[];
  /** Done, but not on the shared branch yet. */
  unlanded: Task[];
  /** Settled: cancelled, or done and landed (or not tracked). */
  closed: Task[];
}

function byNumber(a: Task, b: Task): number {
  const n = (t: Task) => Number(t.task_id.replace(/^\D+/, '')) || 0;
  return n(a) - n(b);
}

/** A step of an agent's own plan (kept in step by its daemon), not a team task. */
export function isPlanStep(task: Task): boolean {
  return task.source === 'agent_plan';
}

function isClosed(task: Task): boolean {
  return task.status === 'done' || task.status === 'cancelled';
}

/**
 * The view's columns for the team's own tasks: ready to claim, waiting (on
 * dependencies, or a draft), claimed, done but not landed, finished. Agents'
 * plan steps are left out (see planGroups).
 */
export function groupTasks(tasks: Record<string, Task>): TaskGroups {
  const groups: TaskGroups = { ready: [], waiting: [], claimed: [], unlanded: [], closed: [] };
  for (const task of Object.values(tasks)) {
    if (isPlanStep(task)) continue;
    if (task.status === 'claimed') groups.claimed.push(task);
    else if (task.status === 'open') (isReady(task, tasks) ? groups.ready : groups.waiting).push(task);
    else (isUnlanded(task) ? groups.unlanded : groups.closed).push(task);
  }
  groups.ready.sort(byNumber);
  groups.waiting.sort(byNumber);
  groups.claimed.sort(byNumber);
  groups.unlanded.sort((a, b) => b.updated_at - a.updated_at);
  groups.closed.sort((a, b) => b.updated_at - a.updated_at);
  return groups;
}

/** Team tasks a member holds, oldest claim first (its agents' plan steps are
 * shown as plan progress instead). */
export function claimedBy(tasks: Record<string, Task>, userId: string): Task[] {
  return Object.values(tasks)
    .filter((t) => t.status === 'claimed' && t.claimer === userId && !isPlanStep(t))
    .sort((a, b) => (a.claimed_at ?? 0) - (b.claimed_at ?? 0));
}

/** One agent's plan as the board shows it. */
export interface PlanGroup {
  /** The agent lane that wrote it ("adrian-claude"). */
  lane: string;
  /** The person its steps are claimed by ("adrian"). */
  person: string;
  /** "adrian's claude" (or the lane itself when it is not person-agent). */
  label: string;
  steps: Task[];
  done: number;
  /** Steps not cancelled (what "3/5 steps" counts). */
  total: number;
  current: Task | null;
  finished: boolean;
  updatedAt: number;
}

function laneOf(task: Task): string {
  return task.lane || task.claimer || task.created_by;
}

/** "adrian's claude" for lane adrian-claude of person adrian. */
export function planLabel(lane: string, person: string): string {
  if (person && lane.startsWith(`${person}-`) && lane.length > person.length + 1) {
    return `${person}'s ${lane.slice(person.length + 1)}`;
  }
  return person && person !== lane ? `${person}'s ${lane}` : lane;
}

/**
 * Agents' plan steps grouped by lane: plans with a step still to do first
 * (most recently changed first), then finished ones. Steps keep their order
 * of creation, which is the plan's order.
 */
export function planGroups(tasks: Record<string, Task>): PlanGroup[] {
  const byLane = new Map<string, Task[]>();
  for (const task of Object.values(tasks)) {
    if (!isPlanStep(task)) continue;
    const lane = laneOf(task);
    const list = byLane.get(lane);
    if (list) list.push(task);
    else byLane.set(lane, [task]);
  }
  const groups: PlanGroup[] = [];
  for (const [lane, steps] of byLane) {
    steps.sort(byNumber);
    const person = steps[0].created_by;
    const counted = steps.filter((t) => t.status !== 'cancelled');
    groups.push({
      lane,
      person,
      label: planLabel(lane, person),
      steps,
      done: counted.filter((t) => t.status === 'done').length,
      total: counted.length,
      current: steps.find((t) => t.active && t.status === 'claimed') ?? null,
      finished: steps.every(isClosed),
      updatedAt: Math.max(...steps.map((t) => t.updated_at)),
    });
  }
  return groups.sort((a, b) => Number(a.finished) - Number(b.finished) || b.updatedAt - a.updatedAt);
}

/** The step a lane's agent is on now, and how far its plan is. */
export function laneProgress(
  tasks: Record<string, Task>,
  laneId: string,
): { current: Task | null; done: number; total: number } | null {
  const group = planGroups(tasks).find((g) => g.lane === laneId && !g.finished);
  return group ? { current: group.current, done: group.done, total: group.total } : null;
}

/** Whether this dashboard created the task (its tag matches ours). */
export function isMine(task: Task, myTag: string | null): boolean {
  return !!myTag && !!task.dashboard_tag && task.dashboard_tag === myTag;
}

/** Comma- or newline-separated paths / ids from a form field, deduplicated. */
export function splitList(text: string): string[] {
  return [...new Set(text.split(/[,\n]/).map((p) => p.trim()).filter(Boolean))];
}

/**
 * Directories from the Areas field, as tasks carry them: repo-relative with
 * no slashes at the ends ("./api/", "api/**" -> "api"). The whole repo, a
 * pattern and anything with ".." is not an area and is dropped. The same
 * rules as the relay and the daemon: in an encrypted room only the hash of
 * the result is compared, so a different spelling would reserve nothing.
 */
export function areaList(text: string): string[] {
  const out: string[] = [];
  for (const raw of splitList(text)) {
    const parts = raw.replace(/\\/g, '/').split('/').filter((p) => p && p !== '.');
    while (/^\*{1,2}$/.test(parts[parts.length - 1] ?? '')) parts.pop();
    const area = parts.join('/');
    if (area && !parts.some((p) => p === '..' || p.includes('*')) && !out.includes(area)) out.push(area);
  }
  return out;
}

/**
 * Text someone else wrote, for one line of a card: control characters and
 * the ones that reorder or hide text become spaces (a check must read as the
 * command it is), and it is cut at `max` characters. In an encrypted room
 * the relay cannot do either for us.
 */
export function oneLine(text: string | undefined, max = 200): string {
  const clean = (text ?? '').replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]+/gu, ' ').trim();
  const chars = [...clean];
  return chars.length > max ? `${chars.slice(0, max).join('')}…` : clean;
}

/** An area as the cards show it ("api/"); a locked placeholder stays as it is. */
export function areaLabel(area: string): string {
  const text = oneLine(area, 120);
  return /^(🔒|can't decrypt)/u.test(text) || text.endsWith('…') ? text : `${text}/`;
}

/** A commit hash cut to 8 characters; anything else (a placeholder) as it is. */
export function commitLabel(commit: string | undefined): string {
  return /^[0-9a-f]{8,64}$/i.test(commit ?? '') ? (commit ?? '').slice(0, 8) : oneLine(commit, 40);
}

/** Task ids as the relay writes them ("t3", "3" -> "T3"); others dropped. */
export function taskIds(text: string): string[] {
  const out: string[] = [];
  for (const raw of splitList(text)) {
    const id = raw.toUpperCase().replace(/^T?(\d+)$/, 'T$1');
    if (/^T\d+$/.test(id) && !out.includes(id)) out.push(id);
  }
  return out;
}

/** Why the relay refused a dashboard's task request, in words. */
export function taskRefusal(reason: string | undefined): string {
  switch (reason) {
    case 'limit':
      return "The room's task list is full";
    case 'rate_limited':
      return 'Too fast, try again in a moment';
    case 'not_found':
      return 'A task it depends on does not exist';
    case 'not_owner':
      return 'Only the dashboard that added it can cancel it';
    case 'closed':
      return 'That task is already finished';
    case 'invalid':
      return 'The relay refused it (is your name or the title empty?)';
    case 'not_allowed':
      return 'Dashboards can only add and cancel tasks';
    default:
      return reason ? `Refused: ${reason}` : 'Refused';
  }
}

/** Whether a relay that predates areas dropped the ones we sent with a task. */
export function areasIgnored(sent: string[], kept: Pick<Task, 'areas'> | null | undefined): boolean {
  return !!kept && sent.length > 0 && !kept.areas?.length;
}

/** "18 min left", "2 h left", or "lease lapsing" once it is due. */
export function leaseLabel(task: Task, nowSeconds: number): string {
  if (!task.lease_until) return '';
  const left = task.lease_until - nowSeconds;
  if (left <= 0) return 'lease lapsing';
  const minutes = Math.floor(left / 60);
  if (minutes < 1) return 'under a minute left';
  if (minutes < 120) return `${minutes} min left`;
  return `${Math.floor(minutes / 60)} h left`;
}

/** The result note of a done task, if it left one. */
export function taskResult(task: Task): string {
  for (let i = task.notes.length - 1; i >= 0; i -= 1) {
    if (task.notes[i].kind === 'done' && task.notes[i].text) return task.notes[i].text;
  }
  return '';
}
