/**
 * The Plan view's tasks (src/dashboard/planTasks.ts): which ones belong to the
 * plan, where each stands, its area and its dependencies.
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { isSettled, planSummary, type PlanRow } from '../../src/dashboard/planTasks.ts';
import { NAV_ITEMS } from '../../src/v3/nav.ts';
import type { Task } from '../../src/types.ts';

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
    plan_rev: 1,
    ...fields,
  };
}

const record = (...list: Task[]) => Object.fromEntries(list.map((t) => [t.task_id, t]));

function rows(...list: Task[]): Record<string, PlanRow> {
  return Object.fromEntries(
    planSummary(record(...list)).areas.flatMap((a) => a.rows.map((row) => [row.task.task_id, row])),
  );
}

test('only tasks published with the brief are part of the plan', () => {
  const summary = planSummary(
    record(
      task('T1'),
      task('T2', { plan_rev: 0 }),
      task('T3', { plan_rev: undefined }),
      task('T4', { source: 'agent_plan' }),
    ),
  );
  assert.equal(summary.total, 1);
  assert.equal(summary.areas[0].rows[0].task.task_id, 'T1');
});

test('finished work holds others back until it has landed, when that is tracked', () => {
  const after = (dep: Partial<Task>) =>
    rows(task('T1', { status: 'done', ...dep }), task('T2', { depends_on: ['T1'] })).T2.state;
  assert.equal(after({}), 'ready');
  assert.equal(after({ landing: 'pr' }), 'waiting');
  assert.equal(after({ landing: 'pr', landed: true }), 'ready');
  assert.equal(after({ status: 'cancelled', landing: 'pr' }), 'ready');
  assert.equal(after({ status: 'claimed', claimer: 'ada' }), 'waiting');
  assert.equal(isSettled(undefined), true);
});

test('each task says where it stands', () => {
  const by = rows(
    task('T1', { status: 'done', landing: 'pr', landed: true }),
    task('T2', { status: 'done', landing: 'pr' }),
    task('T3', { status: 'done' }),
    task('T4', { status: 'claimed', claimer: 'ada' }),
    task('T5', { depends_on: ['T1'] }),
    task('T6', { depends_on: ['T1', 'T2'] }),
    task('T7', { draft: true, depends_on: ['T1'] }),
  );
  assert.deepEqual(
    Object.values(by).map((row) => row.state),
    ['landed', 'done', 'landed', 'working', 'ready', 'waiting', 'draft'],
  );
});

test('a dependency names the task, whether it is settled, and what it unlocks', () => {
  const by = rows(
    task('T1', { title: 'Scaffold', status: 'done' }),
    task('T2', { title: 'API', status: 'claimed', claimer: 'ada' }),
    task('T3', { title: 'Pages', depends_on: ['T1', 'T2', 'T2', 'T99'] }),
  );
  assert.deepEqual(
    by.T3.after.map((l) => [l.id, l.title, l.state, l.settled, l.listed]),
    [
      ['T1', 'Scaffold', 'landed', true, true],
      ['T2', 'API', 'working', false, true],
      ['T99', '', null, true, false],
    ],
  );
  assert.deepEqual(by.T2.unlocks.map((l) => l.id), ['T3']);
  assert.deepEqual(by.T3.unlocks, []);
});

test('a task that is finished or cancelled is no longer something another unlocks', () => {
  const by = rows(
    task('T1'),
    task('T2', { depends_on: ['T1'], status: 'done' }),
    task('T3', { depends_on: ['T1'], status: 'cancelled' }),
    task('T4', { depends_on: ['T1'] }),
  );
  assert.deepEqual(by.T1.unlocks.map((l) => l.id), ['T4']);
  assert.equal(by.T3, undefined);
});

test('areas keep the order of the plan, tasks without one in their place', () => {
  const summary = planSummary(
    record(
      task('T10', { areas: ['api'] }),
      task('T2', { areas: ['web', 'api'] }),
      task('T1'),
      task('T3', { areas: ['api'], status: 'done' }),
      task('T4', { areas: ['docs'], status: 'cancelled' }),
    ),
  );
  assert.deepEqual(
    summary.areas.map((a) => [a.area, a.rows.map((r) => r.task.task_id), a.finished]),
    [
      ['', ['T1'], 0],
      ['web', ['T2'], 0],
      ['api', ['T3', 'T10'], 1],
    ],
  );
  assert.equal(summary.total, 4);
  assert.equal(summary.finished, 1);
  assert.equal(summary.counts.cancelled, 1);
});

test('ids and titles written by teammates cannot break it', () => {
  const by = rows(
    task('T1', { depends_on: ['__proto__', 'constructor'], title: '\u202e\u0007' }),
    task('T2', { depends_on: ['T3'] }),
    task('T3', { depends_on: ['T2'] }),
  );
  assert.equal(by.T1.state, 'ready');
  assert.equal(by.T1.after[0].state, null);
  assert.equal(by.T1.title, 'Untitled task');
  // A cycle (the relay refuses them) just waits on itself.
  assert.equal(by.T2.state, 'waiting');
  assert.equal(by.T3.state, 'waiting');
});

test('the Plan view is in the navigation, next to Tasks', () => {
  const ids = NAV_ITEMS.map((item) => item.id);
  assert.equal(ids.indexOf('plan') + 1, ids.indexOf('tasks'));
});
