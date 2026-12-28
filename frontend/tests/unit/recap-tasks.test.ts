/**
 * What the recap says about tasks (src/dashboard/recapTasks.ts).
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { landingText, readyForYou, taskChanges, taskText } from '../../src/dashboard/recapTasks.ts';
import type { Task } from '../../src/types.ts';

function task(id: string, fields: Partial<Task> = {}): Task {
  return {
    task_id: id,
    title: `do ${id}`,
    files: [],
    depends_on: [],
    status: 'open',
    created_by: 'sam',
    created_at: 1,
    updated_at: 1,
    notes: [],
    ...fields,
  };
}

const changes = (...tasks: Task[]) => taskChanges(Object.fromEntries(tasks.map((t) => [t.task_id, t])), 1000, 2000);
const said = (...tasks: Task[]) => changes(...tasks).map((c) => [c.kind, c.at]);
const done = (at: number, fields: Partial<Task> = {}) =>
  task('T1', {
    status: 'done',
    claimer: 'ada',
    claimed_at: 500,
    updated_at: at,
    notes: [{ user_id: 'ada', text: 'ok', timestamp: at, kind: 'done' }],
    ...fields,
  });

test('finished counts by when it was finished, not by its last update', () => {
  assert.deepEqual(said(done(1500)), [['finished', 1500]]);
  assert.deepEqual(said(done(1500, { updated_at: 3000 })), [['finished', 1500]]);
  assert.deepEqual(said(done(900)), []);
  // Finished without a word.
  assert.deepEqual(said(done(1500, { notes: [] })), [['finished', 1500]]);
});

test('landing is news of its own when the work was finished before', () => {
  const landed = { landing: 'pr', landed: true, updated_at: 1500 } as const;
  assert.deepEqual(said(done(900, landed)), [['landed', 1500]]);
  assert.deepEqual(said(done(900, { ...landed, notes: [] })), [['landed', 1500]]);
  const [both] = changes(done(1400, landed));
  assert.deepEqual([both.kind, landingText(both)], ['finished', 'landed']);
  const [waiting] = changes(done(1400, { landing: 'pr' }));
  assert.equal(landingText(waiting), 'not landed yet');
  assert.equal(landingText(changes(done(1400))[0]), '', 'landing is not tracked');
});

test('started, cancelled and added, but no plan steps or drafts', () => {
  assert.deepEqual(said(task('T1', { status: 'claimed', claimer: 'ada', claimed_at: 1200, created_at: 1100 })), [
    ['started', 1200],
  ]);
  // Finished only after the stretch being recapped.
  assert.deepEqual(said(done(2500, { claimed_at: 1200 })), [['started', 1200]]);
  assert.deepEqual(said(task('T1', { status: 'cancelled', updated_at: 1300 })), [['cancelled', 1300]]);
  assert.deepEqual(said(task('T1', { created_at: 1100 })), [['added', 1100]]);
  assert.deepEqual(said(done(1500, { source: 'agent_plan' }), task('T2', { created_at: 1100, draft: true })), []);
});

test('finished ones come first, and you are called you', () => {
  const list = changes(
    task('T2', { created_at: 1900 }),
    task('T3', { status: 'claimed', claimer: 'lin', claimed_at: 1800 }),
    done(1100),
  );
  assert.deepEqual(list.map((c) => taskText(c, 'ada')), ['You finished T1: do T1', 'lin started T3: do T3', 'T2: do T2 was added']);
  assert.equal(taskText(list[0]), 'ada finished T1: do T1');
});

test('a task is ready for you once what it needs is done', () => {
  const mine = task('T2', { depends_on: ['T1'], suggested_for: 'ada' });
  const ready = (...tasks: Task[]) => {
    const byId = Object.fromEntries(tasks.map((t) => [t.task_id, t]));
    return readyForYou(byId, taskChanges(byId, 1000, 2000), 'ada').map((r) => [r.task.task_id, r.at]);
  };
  assert.deepEqual(ready(done(1500), mine), [['T2', 1500]]);
  assert.deepEqual(ready(done(1500, { landing: 'pr' }), mine), [], 'still has to land');
  assert.deepEqual(ready(done(900), mine), [], 'was ready before you left');
  assert.deepEqual(ready(done(1500), { ...mine, suggested_for: 'lin' }), []);
});
