/**
 * Task frames from the dashboard and their answers (src/dashboard/taskRequests.ts).
 * Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { TASK_REPLY_TIMEOUT_MS, TaskReplies, addTaskRequest, cancelTaskRequest } from '../../src/dashboard/taskRequests.ts';

const task = { asName: 'ada', title: 'Fix it', body: 'soon', files: ['a.ts'], areas: [], dependsOn: ['t1'], suggestedFor: 'ben' };

test('a task belongs to the room’s one repo, or to every repo when there are several', () => {
  const frame = addTaskRequest(task, ['r1', '', 'r1'], 'key');
  assert.equal(frame.repo_id, 'r1');
  assert.equal(frame.as_name, 'ada');
  assert.deepEqual(frame.depends_on, ['t1']);
  assert.ok(!('areas' in frame), 'an older relay never sees areas nobody asked for');
  assert.equal(addTaskRequest(task, ['r1', 'r2'], 'key').repo_id, '');
  assert.equal(addTaskRequest(task, [], 'key').repo_id, '');
  assert.deepEqual(addTaskRequest({ ...task, areas: ['src'] }, [], 'key').areas, ['src']);
});

test('answers find their request once; anything else is ignored', async () => {
  const replies = new TaskReplies();
  const { request_id } = cancelTaskRequest('t1', 'key');
  const answer = replies.wait(request_id);
  const reply = (id: unknown, ok: boolean) => replies.answer({ type: 'task_reply', request_id: id, ok } as never);
  reply('dash-someone-else', false);
  reply('constructor', false);
  reply(undefined, false);
  reply(request_id, true);
  reply(request_id, false);
  assert.equal((await answer)?.ok, true);
});

test('no answer in time resolves to null', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const answer = new TaskReplies().wait('dash-1');
  t.mock.timers.tick(TASK_REPLY_TIMEOUT_MS);
  assert.equal(await answer, null);
});
