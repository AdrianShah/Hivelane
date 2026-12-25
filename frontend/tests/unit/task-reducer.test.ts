/**
 * The dashboard's task list (src/dashboard/taskReducer.ts): task_update frames
 * folded newest-wins, the Tasks view's columns, and the lane card helpers.
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_TRACKED_TASKS,
  applyTaskEvent,
  areaLabel,
  areaList,
  areasIgnored,
  blockers,
  claimedBy,
  commitLabel,
  groupTasks,
  isMine,
  isReady,
  isSettled,
  isUnlanded,
  laneProgress,
  leaseLabel,
  oneLine,
  planGroups,
  planLabel,
  splitList,
  taskIds,
  taskRefusal,
  taskResult,
  usesPlanDetails,
  waitingFor,
} from '../../src/dashboard/taskReducer.ts';
import type { Task, TaskUpdate } from '../../src/types.ts';

const T0 = 1_700_000_000;

function task(id: string, fields: Partial<Task> = {}): Task {
  return {
    task_id: id,
    title: `task ${id}`,
    files: [],
    depends_on: [],
    status: 'open',
    created_by: 'sam',
    created_at: T0,
    updated_at: T0,
    notes: [],
    ...fields,
  };
}

const update = (t: Task): TaskUpdate => ({ type: 'task_update', task: t });

test('newer snapshots replace older ones, older ones are ignored', () => {
  let tasks = applyTaskEvent({}, update(task('T1', { status: 'claimed', claimer: 'ada', updated_at: T0 + 5 })));
  // A feed event queued before the dashboard joined arrives after its catch-up.
  tasks = applyTaskEvent(tasks, update(task('T1', { updated_at: T0 })));
  assert.equal(tasks.T1.status, 'claimed');
  tasks = applyTaskEvent(tasks, update(task('T1', { status: 'done', updated_at: T0 + 9 })));
  assert.equal(tasks.T1.status, 'done');
});

test('unsafe ids never reach the record', () => {
  const tasks = applyTaskEvent({}, update(task('__proto__')));
  assert.deepEqual(Object.keys(tasks), []);
  assert.equal(({} as Record<string, unknown>).status, undefined);
});

test('the oldest finished tasks go first past the cap', () => {
  let tasks: Record<string, Task> = {};
  tasks = applyTaskEvent(tasks, update(task('T0', { status: 'done' })));
  for (let i = 1; i <= MAX_TRACKED_TASKS; i += 1) tasks = applyTaskEvent(tasks, update(task(`T${i}`)));
  assert.equal(Object.keys(tasks).length, MAX_TRACKED_TASKS);
  assert.equal(tasks.T0, undefined);
  assert.ok(tasks.T1);
});

test('columns: ready, waiting on dependencies, claimed, done', () => {
  const tasks: Record<string, Task> = {
    T1: task('T1', { status: 'claimed', claimer: 'ada', claimed_at: T0 }),
    T2: task('T2', { depends_on: ['T1'] }),
    T3: task('T3'),
    T4: task('T4', { status: 'done', updated_at: T0 + 1 }),
    T5: task('T5', { status: 'cancelled', updated_at: T0 + 2 }),
    T6: task('T6', { depends_on: ['T4', 'T99'] }),
  };
  const groups = groupTasks(tasks);
  assert.deepEqual(groups.ready.map((t) => t.task_id), ['T3', 'T6']);
  assert.deepEqual(groups.waiting.map((t) => t.task_id), ['T2']);
  assert.deepEqual(groups.claimed.map((t) => t.task_id), ['T1']);
  assert.deepEqual(groups.closed.map((t) => t.task_id), ['T5', 'T4']);
  assert.equal(isReady(tasks.T2, tasks), false);
  assert.deepEqual(claimedBy(tasks, 'ada').map((t) => t.task_id), ['T1']);
  assert.deepEqual(claimedBy(tasks, 'ben'), []);
});

test('lease labels and results', () => {
  assert.equal(leaseLabel(task('T1', { lease_until: T0 + 18 * 60 + 30 }), T0), '18 min left');
  assert.equal(leaseLabel(task('T1', { lease_until: T0 + 3 * 3600 }), T0), '3 h left');
  assert.equal(leaseLabel(task('T1', { lease_until: T0 + 20 }), T0), 'under a minute left');
  assert.equal(leaseLabel(task('T1', { lease_until: T0 - 1 }), T0), 'lease lapsing');
  assert.equal(leaseLabel(task('T1'), T0), '');
  const done = task('T1', {
    status: 'done',
    notes: [
      { user_id: 'ada', text: 'halfway', timestamp: T0, kind: 'note' },
      { user_id: 'ada', text: 'PR #12', timestamp: T0 + 1, kind: 'done' },
    ],
  });
  assert.equal(taskResult(done), 'PR #12');
  assert.equal(taskResult(task('T2')), '');
});

function step(id: string, fields: Partial<Task> = {}): Task {
  return task(id, {
    source: 'agent_plan',
    lane: 'adrian-claude',
    created_by: 'adrian',
    claimer: 'adrian',
    status: 'claimed',
    ...fields,
  });
}

test('agent plan steps are grouped by lane, out of the team columns and lane task lists', () => {
  const tasks: Record<string, Task> = {
    T1: step('T1', { status: 'done', updated_at: T0 + 1 }),
    T2: step('T2', { active: true }),
    T3: step('T3'),
    T4: step('T4', { status: 'cancelled' }),
    T5: task('T5', { status: 'claimed', claimer: 'adrian' }),
    T6: step('T6', { lane: 'sam-codex', created_by: 'sam', claimer: 'sam', status: 'done', updated_at: T0 + 9 }),
  };
  const groups = groupTasks(tasks);
  assert.deepEqual(groups.claimed.map((t) => t.task_id), ['T5']);
  assert.deepEqual(groups.closed, []);
  assert.deepEqual(claimedBy(tasks, 'adrian').map((t) => t.task_id), ['T5']);

  const plans = planGroups(tasks);
  // Plans with work left come first, finished ones after.
  assert.deepEqual(plans.map((p) => [p.label, p.done, p.total, p.finished]), [
    ["adrian's claude", 1, 3, false],
    ["sam's codex", 1, 1, true],
  ]);
  assert.equal(plans[0].current?.task_id, 'T2');
  assert.deepEqual(plans[0].steps.map((t) => t.task_id), ['T1', 'T2', 'T3', 'T4']);

  assert.deepEqual(laneProgress(tasks, 'adrian-claude'), { current: tasks.T2, done: 1, total: 3 });
  // A finished plan is no longer a lane's progress.
  assert.equal(laneProgress(tasks, 'sam-codex'), null);
  assert.equal(laneProgress(tasks, 'nobody'), null);
});

test('plan labels', () => {
  assert.equal(planLabel('adrian-claude', 'adrian'), "adrian's claude");
  assert.equal(planLabel('adrian', 'adrian'), 'adrian');
  assert.equal(planLabel('ci-bot', 'adrian'), "adrian's ci-bot");
});

test('a dashboard spots its own tasks by tag', () => {
  assert.equal(isMine(task('T1', { dashboard_tag: 'abc' }), 'abc'), true);
  assert.equal(isMine(task('T1', { dashboard_tag: 'abc' }), 'xyz'), false);
  assert.equal(isMine(task('T1'), null), false);
  assert.equal(isMine(task('T1', { dashboard_tag: '' }), ''), false);
});

test('form fields: file lists and task ids', () => {
  assert.deepEqual(splitList(' a.py, b.py,\na.py ,, '), ['a.py', 'b.py']);
  assert.deepEqual(taskIds('t3, 4, T5, nope, T3'), ['T3', 'T4', 'T5']);
  assert.match(taskRefusal('limit'), /full/);
  assert.match(taskRefusal('something_new'), /something_new/);
});

/** A room of tasks by id. */
const room = (...list: Task[]): Record<string, Task> => Object.fromEntries(list.map((t) => [t.task_id, t]));

test('ready: open, not a draft, every dependency cancelled, or done and landed where that is tracked', () => {
  const after = task('T9', { depends_on: ['T1'] });
  const readyAfter = (dep: Partial<Task>) => isReady(after, room(task('T1', dep), after));
  assert.equal(readyAfter({ status: 'open' }), false);
  assert.equal(readyAfter({ status: 'claimed' }), false);
  assert.equal(readyAfter({ status: 'cancelled' }), true);
  assert.equal(readyAfter({ status: 'cancelled', landing: 'pr' }), true);
  // Not tracked: done is enough, as before landing existed.
  assert.equal(readyAfter({ status: 'done' }), true);
  assert.equal(readyAfter({ status: 'done', landing: '', landed: false }), true);
  for (const landing of ['push', 'pr'] as const) {
    assert.equal(readyAfter({ status: 'done', landing }), false);
    assert.equal(readyAfter({ status: 'done', landing, landed: true }), true);
    // The relay says landed only of finished work; a stray flag opens nothing.
    assert.equal(readyAfter({ status: 'claimed', landing, landed: true }), false);
  }
  // Every one of them, and a draft never.
  const two = task('T8', { depends_on: ['T1', 'T2'] });
  assert.equal(isReady(two, room(task('T1', { status: 'done' }), task('T2'), two)), false);
  assert.equal(isReady(task('T1', { draft: true }), {}), false);
  assert.equal(isReady(task('T1', { status: 'claimed' }), {}), false);
  // Pruned by the relay long ago, or a name every object has.
  assert.equal(isReady(task('T1', { depends_on: ['T77', 'constructor'] }), {}), true);
});

test('done but not landed is its own group, and landed work is finished', () => {
  const tasks = room(
    task('T1', { status: 'done', landing: 'pr', updated_at: T0 + 1 }),
    task('T2', { status: 'done', landing: 'push', updated_at: T0 + 2 }),
    task('T3', { status: 'done', landing: 'pr', landed: true }),
    task('T4', { status: 'done' }),
    task('T5', { draft: true }),
    task('T6', { status: 'cancelled', landing: 'pr' }),
  );
  const groups = groupTasks(tasks);
  assert.deepEqual(groups.unlanded.map((t) => t.task_id), ['T2', 'T1']);
  assert.deepEqual(groups.closed.map((t) => t.task_id).sort(), ['T3', 'T4', 'T6']);
  assert.deepEqual(groups.waiting.map((t) => t.task_id), ['T5']);
  assert.deepEqual(groups.ready, []);
  assert.equal(isUnlanded(tasks.T1), true);
  assert.equal(isSettled(tasks.T1), false);
  assert.equal(isUnlanded(tasks.T6), false);
});

test('what a task waits for, in words', () => {
  const tasks = room(
    task('T1', { status: 'claimed' }),
    task('T2', { status: 'claimed', landing: 'pr' }),
    task('T3', { status: 'done', landing: 'pr' }),
    task('T4', { status: 'done', landing: 'push' }),
    task('T5', { status: 'done', landing: 'pr', landed: true }),
  );
  const words = (depends_on: string[], fields: Partial<Task> = {}) =>
    waitingFor(task('T9', { depends_on, ...fields }), tasks);
  assert.equal(words([]), '');
  assert.equal(words(['T5']), '');
  assert.equal(words(['T3']), 'waiting for T3 to land');
  assert.equal(words(['T3', 'T5', 'T4']), 'waiting for T3 and T4 to land');
  assert.equal(words(['T1']), 'waiting for T1 to be finished');
  assert.equal(words(['T2']), 'waiting for T2 to be finished and land');
  assert.equal(words(['T1', 'T3']), 'waiting for T3 to land, and T1 to be finished');
  assert.equal(words(['T3'], { draft: true }), 'draft, waiting for someone to start the plan');
  assert.equal(words(['T3'], { status: 'claimed' }), '');
  assert.equal(waitingFor(tasks.T3, tasks), 'done, waiting for its pull request to merge');
  assert.equal(waitingFor(tasks.T4, tasks), 'done, waiting for its commits to reach the shared branch');
  assert.equal(waitingFor(tasks.T5, tasks), '');
  assert.deepEqual(blockers(task('T9', { depends_on: ['T5', 'T3', 'T99'] }), tasks).map((t) => t.task_id), ['T3']);
  // Words and readiness never disagree about an open task.
  for (const deps of [[], ['T1'], ['T2'], ['T3'], ['T4'], ['T5']]) {
    const t = task('T9', { depends_on: deps });
    assert.equal(isReady(t, tasks), waitingFor(t, tasks) === '');
  }
});

test('a room whose relay sends the new fields empty, or not at all, uses no plan details', () => {
  const empty: Partial<Task> = {
    areas: [], check: '', plan_rev: 0, draft: false, landing: '', landed: false,
    branch: '', commit: '', pr: 0, issue: 0, created_bound: true, claim_tag: 'abc',
  };
  assert.equal(usesPlanDetails(room(task('T1'), task('T2', { ...empty, depends_on: ['T1'] }))), false);
  for (const used of [{ areas: ['api'] }, { check: 'npm test' }, { draft: true }, { landing: 'pr' as const }, { pr: 4 }]) {
    assert.equal(usesPlanDetails(room(task('T1'), task('T2', { ...empty, ...used }))), true);
  }
});

test('past the cap, a task still waiting to land outlives settled ones', () => {
  let tasks: Record<string, Task> = {};
  tasks = applyTaskEvent(tasks, update(task('T0', { status: 'done', landing: 'pr' })));
  tasks = applyTaskEvent(tasks, update(task('T1', { status: 'done' })));
  for (let i = 2; i <= MAX_TRACKED_TASKS; i += 1) tasks = applyTaskEvent(tasks, update(task(`T${i}`)));
  assert.ok(tasks.T0);
  assert.equal(tasks.T1, undefined);
});

test('areas from the form, and how they read', () => {
  assert.deepEqual(areaList('api, ./web/components/, /docs/, api/**, src\\ui, api//v2'), [
    'api', 'web/components', 'docs', 'src/ui', 'api/v2',
  ]);
  assert.deepEqual(areaList('., /, ../other, api/../.., **, *, src/*/api, api*'), []);
  assert.equal(areaLabel('api'), 'api/');
  assert.equal(areaLabel('🔒 3f9a1c'), '🔒 3f9a1c');
  assert.equal(areaLabel("can't decrypt·3f9a1c"), "can't decrypt·3f9a1c");
});

test("a teammate's one-line text loses control and reordering characters, and is cut", () => {
  assert.equal(oneLine('npm test\n\u001b[2Krm -rf /'), 'npm test [2Krm -rf /');
  assert.equal(oneLine('npm \u202etset'), 'npm  tset');
  assert.equal(oneLine('x'.repeat(10), 4), 'xxxx…');
  assert.equal(oneLine(undefined), '');
  assert.equal(commitLabel('0123456789abcdef0123456789abcdef01234567'), '01234567');
  assert.equal(commitLabel('🔒 3f9a1c'), '🔒 3f9a1c');
});

test('a relay that dropped the areas is noticed', () => {
  assert.equal(areasIgnored(['api'], {}), true);
  assert.equal(areasIgnored(['api'], { areas: [] }), true);
  assert.equal(areasIgnored(['api'], { areas: ['api'] }), false);
  assert.equal(areasIgnored([], {}), false);
  assert.equal(areasIgnored(['api'], null), false);
});
