/**
 * The live connection (src/dashboard/relayConnection.ts) against a fake
 * socket: joining, drops and backoff, the closes that end it, approval, the
 * order of decrypted frames, and that closing it leaves nothing running.
 * Run: npm run test:unit.
 */
import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createAccessState, reduceAccess } from '../../src/dashboard/accessReducer.ts';
import { openRelayConnection, parseFrame } from '../../src/dashboard/relayConnection.ts';
import { RelayPaths } from '../../src/dashboard/relayPaths.ts';
import { createRoomState, reduceRoom } from '../../src/dashboard/roomReducer.ts';
import { createSessionLog, reduceSessionLog } from '../../src/dashboard/sessionLog.ts';
import { Backoff, RECONNECT_BASE_MS, RECONNECT_MAX_MS } from '../../src/reconnect.ts';
import { MEMBER_REVOKED_REASON } from '../../src/roomAccess.ts';
import { activity, conflict } from './fixtures.ts';

const T0 = 1_700_000_000;
const SETTINGS = { type: 'room_settings', block_window_seconds: 60, warn_window_seconds: 300 };
const POLICY = { type: 'room_policy_update', require_approval: false };
const joined = (user_id: string) => ({ type: 'user_joined', user_id });

class FakeSocket {
  static readonly OPEN = 1;
  static all: FakeSocket[] = [];
  readyState = 0;
  sent: { type: string }[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor() {
    FakeSocket.all.push(this);
  }
  send(data: string): void {
    this.sent.push(JSON.parse(data));
  }
  close(): void {
    this.readyState = 3;
  }
  /** The relay accepts it and sends these frames. */
  accept(...frames: object[]): void {
    this.readyState = 1;
    this.onopen?.();
    this.receive(...frames);
  }
  receive(...frames: object[]): void {
    for (const frame of frames) this.onmessage?.({ data: JSON.stringify(frame) });
  }
  drop(code: number): void {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

/** Decoding is async: let the chain run dry. */
const settle = () => new Promise((resolve) => setImmediate(resolve));

function start(t: TestContext) {
  const realSocket = globalThis.WebSocket;
  globalThis.WebSocket = FakeSocket as never;
  FakeSocket.all = [];
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: T0 * 1000 });
  // The longest wait the jitter allows.
  t.mock.method(Math, 'random', () => 1);
  t.after(() => {
    globalThis.WebSocket = realSocket;
  });
  const credentials = { isOwner: false, tabInvite: 'invite' as string | null };
  const world = {
    room: createRoomState(),
    access: createAccessState({ ...credentials }),
    log: createSessionLog(),
    toasts: [] as string[],
    tokens: [] as string[],
    socketRef: { current: null as WebSocket | null },
    paths: new RelayPaths(),
  };
  const connection = openRelayConnection({
    roomId: 'K7M2PQ2X',
    wsUrl: 'ws://relay/ws/K7M2PQ2X',
    pass: {
      join: () => ({ type: 'join', name: null, role: 'spectator' }),
      credentials: () => ({ ...credentials }),
      rememberMember: (token) => world.tokens.push(token),
      forgetMember: () => {
        credentials.tabInvite = null;
      },
    },
    e2eKey: null,
    socketRef: world.socketRef,
    paths: world.paths,
    updateRoom: (action) => {
      world.room = reduceRoom(world.room, action);
    },
    updateAccess: (action) => {
      world.access = reduceAccess(world.access, action);
    },
    recordFeedEvent: (action) => {
      world.log = reduceSessionLog(world.log, action);
    },
    onPlanReply: () => true,
    onTaskReply: () => {},
    showToast: (message) => world.toasts.push(message),
  });
  return { world, connection, tick: (ms: number) => t.mock.timers.tick(ms), last: () => FakeSocket.all.at(-1)! };
}

test('backoff doubles up to its cap, jittered, and starts over once admitted', (t) => {
  t.mock.method(Math, 'random', () => 1);
  const backoff = new Backoff();
  assert.deepEqual([1, 2, 3, 4, 5, 6, 7].map(() => backoff.next()), [1000, 2000, 4000, 8000, 16_000, RECONNECT_MAX_MS, RECONNECT_MAX_MS]);
  backoff.reset();
  assert.equal(backoff.next(), RECONNECT_BASE_MS);
  t.mock.method(Math, 'random', () => 0);
  assert.equal(new Backoff().next(), RECONNECT_BASE_MS / 2, 'never less than half');
});

test('backoff: the relay’s retry_after wins once, whatever the attempt', () => {
  const backoff = new Backoff();
  backoff.retryAfter(7);
  assert.equal(backoff.next(), 7000);
  assert.ok(backoff.next() <= 2 * RECONNECT_BASE_MS);
  backoff.retryAfter(undefined);
  assert.ok(backoff.next() > 0);
});

test('a frame that is not JSON is dropped without repeating it in the console', (t) => {
  const warn = t.mock.method(console, 'warn', () => {});
  assert.deepEqual(parseFrame('{"type":"x"}'), { type: 'x' });
  assert.equal(parseFrame('secret{'), null);
  assert.ok(!warn.mock.calls.flatMap((call) => call.arguments).join(' ').includes('secret'));
});

test('joins when the socket opens, is live only once the relay sends the room', async (t) => {
  const { world, last } = start(t);
  assert.equal(world.access.status, 'connecting');
  last().accept();
  assert.deepEqual(last().sent.map((f) => f.type), ['join']);
  assert.equal(world.access.status, 'connecting', 'the relay may still reject it');
  last().receive(SETTINGS, POLICY, joined('ada'), activity('ada', T0, ['a.ts']));
  assert.equal(world.access.status, 'connected');
  await settle();
  assert.equal(world.room.users.ada.changes.length, 1);
  assert.equal(world.room.requireApproval, false);
  assert.deepEqual(world.room.activity, [], 'the catch-up roster is not activity');
  last().receive({ type: 'hivelane_feed', events: [joined('ben')] });
  await settle();
  assert.deepEqual(world.room.activity.map((a) => a.text), ['ben joined']);
});

test('a drop reconnects once, backs off, and the replayed room holds nothing twice', async (t) => {
  const { world, tick, last } = start(t);
  const catchUp = [SETTINGS, POLICY, joined('ada'), joined('ben'), activity('ada', T0, ['a.ts']), conflict(['ada', 'ben'], T0, 'a.ts')];
  last().accept(...catchUp);
  await settle();
  const before = { room: world.room, touches: world.log.touches.length, timeline: world.log.timeline.length };

  last().drop(1006);
  assert.equal(world.access.status, 'disconnected');
  assert.equal(world.socketRef.current, null);
  tick(RECONNECT_BASE_MS - 1);
  assert.equal(FakeSocket.all.length, 1);
  tick(1);
  assert.equal(FakeSocket.all.length, 2);
  last().drop(1013);
  tick(RECONNECT_BASE_MS);
  assert.equal(FakeSocket.all.length, 2, 'the second wait is longer');
  tick(RECONNECT_BASE_MS);
  assert.equal(FakeSocket.all.length, 3);

  last().accept(...catchUp);
  await settle();
  assert.equal(world.access.status, 'connected');
  assert.deepEqual(world.room.users, before.room.users);
  assert.deepEqual(world.room.conflicts, before.room.conflicts);
  assert.equal(world.log.touches.length, before.touches);
  assert.equal(world.log.timeline.length, before.timeline);
  last().drop(1006);
  tick(RECONNECT_BASE_MS);
  assert.equal(FakeSocket.all.length, 4, 'admitted in between: the backoff started over');
});

test('someone who left while the socket was down is greyed out, also when nothing follows the roster', async (t) => {
  const { world, tick, last } = start(t);
  last().accept(SETTINGS, POLICY, joined('ada'), joined('ben'));
  await settle();
  tick(2000);
  last().drop(1006);
  tick(RECONNECT_BASE_MS);
  last().accept(SETTINGS, POLICY, joined('ada'));
  await settle();
  assert.equal(world.room.users.ben.offlineSince, null, 'the roster may still be arriving');
  tick(2000);
  assert.ok(world.room.users.ben.offlineSince);
  assert.equal(world.room.users.ada.offlineSince, null);
});

for (const [code, status] of [[4403, 'refused'], [4404, 'room_missing'], [4004, 'room_missing']] as const) {
  test(`close code ${code} ends it: ${status}, no further attempt`, (t) => {
    const { world, tick, last } = start(t);
    last().accept();
    last().drop(code);
    assert.equal(world.access.status, status);
    tick(10 * RECONNECT_MAX_MS);
    assert.equal(FakeSocket.all.length, 1);
  });
}

test('approval: waits, is let in and remembers the token; a refusal is not retried', async (t) => {
  const { world, tick, last } = start(t);
  last().accept({ type: 'join_pending', reason: 'an owner has to approve' });
  assert.equal(world.access.status, 'pending');
  last().receive({ type: 'join_resolved', request_id: 'r1', approved: true }, { type: 'member_token', token: 'tok' }, SETTINGS);
  await settle();
  assert.equal(world.access.status, 'connected');
  assert.equal(world.access.accessNotice, null);
  assert.deepEqual(world.tokens, ['tok']);

  last().drop(1006);
  tick(RECONNECT_BASE_MS);
  last().accept({ type: 'join_pending', reason: 'wait' }, { type: 'room_rejected', reason: 'an owner said no' });
  assert.equal(world.access.status, 'refused');
  assert.equal(world.access.accessNotice, 'an owner said no');
  last().drop(1000);
  tick(10 * RECONNECT_MAX_MS);
  assert.equal(world.access.status, 'refused');
  assert.equal(FakeSocket.all.length, 2);
  assert.deepEqual(world.toasts, []);
});

test('removed by an owner: refused, and the invite that let it in is forgotten', (t) => {
  const { world, last } = start(t);
  last().accept(SETTINGS, { type: 'room_rejected', reason: MEMBER_REVOKED_REASON });
  assert.equal(world.access.status, 'refused');
  assert.equal(world.access.tabInvite, null);
});

test('a room that is gone says so and stops', (t) => {
  const { world, last } = start(t);
  last().accept({ type: 'room_rejected', reason: 'no such room' });
  assert.equal(world.access.status, 'room_missing');
  assert.deepEqual(world.toasts, ['no such room']);
});

test('close: no socket, timer or late frame survives it, and the state starts empty', async (t) => {
  const { world, connection, tick, last } = start(t);
  last().accept(SETTINGS, POLICY, joined('ada'), activity('ada', T0, ['a.ts']));
  await settle();
  const socket = last();
  // Still in the decoder when the connection ends: another room's state must not see it.
  socket.receive(activity('ben', T0, ['b.ts']));
  connection.requestMergeOrder(0);
  connection.close();
  await settle();
  tick(10 * RECONNECT_MAX_MS);
  assert.equal(socket.readyState, 3);
  assert.equal(world.socketRef.current, null);
  assert.equal(FakeSocket.all.length, 1);
  assert.deepEqual(socket.sent.map((f) => f.type), ['join']);
  assert.deepEqual(world.room, createRoomState());
  assert.equal(world.access.status, 'connecting');
  assert.deepEqual(world.log, createSessionLog());
  assert.equal(world.paths.relayPath('a.ts'), 'a.ts');
  assert.deepEqual(world.paths.repoIds(), []);
});

test('close before the socket opened (StrictMode runs effects twice): it never joins', (t) => {
  const { connection, tick, last } = start(t);
  connection.close();
  last().accept();
  assert.deepEqual(last().sent, []);
  last().drop(1006);
  tick(10 * RECONNECT_MAX_MS);
  assert.equal(FakeSocket.all.length, 1);
});

test('merge order advice: asked once after a burst, asked again when the relay was too busy', async (t) => {
  const { tick, last } = start(t);
  const pending = { type: 'pending_update', user_id: 'ada', files: [{ path: 'a.ts' }], timestamp: T0 };
  last().accept(SETTINGS, POLICY, joined('ada'), pending, pending);
  await settle();
  tick(2500);
  const asked = () => last().sent.filter((f) => f.type === 'merge_order_request') as unknown as { request_id: string }[];
  assert.equal(asked().length, 1);
  last().receive({ type: 'merge_order', request_id: asked()[0].request_id, reason: 'rate_limited' });
  tick(3000);
  assert.equal(asked().length, 2);
});
