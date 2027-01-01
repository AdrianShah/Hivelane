/**
 * The lanes and held edits the v3 views show (src/dashboard/laneViews.ts),
 * derived from the room's state and the session log. Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { deriveLane } from '../../src/dashboard/laneFacts.ts';
import { buildLaneViews, claimedTasks, usersInConflict } from '../../src/dashboard/laneViews.ts';
import { createRoomState, reduceRoom } from '../../src/dashboard/roomReducer.ts';
import { createSessionLog, reduceSessionLog } from '../../src/dashboard/sessionLog.ts';
import type { FeedEvent } from '../../src/types.ts';
import { activity, conflict, decision } from './fixtures.ts';

const T0 = 1_700_000_000;

/** What App derives after these frames, `seconds` after T0. */
function views(events: FeedEvent[], seconds = 0) {
  const nowSeconds = T0 + seconds;
  let room = createRoomState();
  let log = createSessionLog();
  for (const event of events) {
    room = reduceRoom(room, { type: 'event', event, live: true, clock: { relaySeconds: T0, localMs: T0 * 1000 } });
    log = reduceSessionLog(log, event);
  }
  const userIds = Object.keys(room.users);
  return buildLaneViews({
    userIds,
    users: room.users,
    log,
    laneDerived: Object.fromEntries(userIds.map((id) => [id, deriveLane(log, id, room.users[id], nowSeconds)])),
    releasedAt: room.releasedAt,
    queuedAt: room.queuedAt,
    conflictedUsers: usersInConflict(room.conflicts),
    tasks: room.tasks,
    tasksByClaimer: claimedTasks(room.tasks),
    nowSeconds,
  });
}

test('a lane shows its latest file, its edit times and whether it is in a conflict', () => {
  const { lanes, held } = views([
    activity('ada', T0 - 9, ['a.ts']),
    activity('ada', T0 - 2, ['b.ts']),
    activity('ben', T0 - 5, ['b.ts']),
    conflict(['ada', 'cy'], T0, 'b.ts'),
  ]);
  const [ada, ben] = lanes;
  assert.equal(ada.id, 'ada');
  assert.equal(ada.currentFile, 'b.ts');
  assert.deepEqual(ada.editTimes, [T0 - 9, T0 - 2]);
  assert.deepEqual([ada.inConflict, ben.inConflict], [true, false]);
  assert.deepEqual(held, []);
});

test('a blocked edit is held until it is released, newest first', () => {
  const blocks = [
    activity('ada', T0 - 20, ['a.ts']),
    activity('ben', T0 - 20, ['b.ts']),
    decision('ada', T0 - 10, 'a.ts', 'block', { queue_position: 2 }),
    decision('ben', T0 - 5, 'b.ts', 'block'),
  ];
  const { held } = views(blocks);
  assert.deepEqual(held.map((h) => [h.user_id, h.file_path, h.queue_position]), [['ben', 'b.ts', 0], ['ada', 'a.ts', 2]]);
  const released = views([...blocks, { type: 'hold_released', user_id: 'ada', file_path: 'a.ts', timestamp: T0 } as FeedEvent]);
  assert.deepEqual(released.held.map((h) => h.user_id), ['ben']);
});

test('a warning is not a held edit', () => {
  assert.deepEqual(views([activity('ada', T0, ['a.ts']), decision('ada', T0, 'a.ts', 'warn')]).held, []);
});

test('claimed tasks are listed on their claimer’s lane', () => {
  const task = (task_id: string, status: string, claimer: string) =>
    ({ type: 'task_update', task: { task_id, title: task_id, status, claimer, updated_at: T0 } }) as never;
  const { lanes } = views([activity('ada', T0, ['a.ts']), task('t1', 'claimed', 'ada'), task('t2', 'open', '')]);
  assert.deepEqual(lanes[0].claimedTasks.map((t) => t.task_id), ['t1']);
});
