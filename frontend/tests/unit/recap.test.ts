/**
 * "While you were away": which absences count, where the recap's events come
 * from, and what it says.
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  NOT_AWAY,
  clipRange,
  rangeWindow,
  reduceAway,
  restoreAway,
  type AwayAction,
  type AwayWindow,
} from '../../src/dashboard/away.ts';
import { buildRecap, collisionDetail, editsBehind } from '../../src/dashboard/recap.ts';
import { foldHistory, recapSource } from '../../src/dashboard/recapHistory.ts';
import {
  collisionText,
  fileList,
  personText,
  planText,
  recapSummary,
  recapText,
} from '../../src/dashboard/recapText.ts';
import type { RecapContext } from '../../src/dashboard/recapTypes.ts';
import {
  MAX_TOUCHES,
  createSessionLog,
  reduceSessionLog,
  type SessionLogAction,
} from '../../src/dashboard/sessionLog.ts';
import { loadLastSeen, parseLastSeen, saveLastSeen } from '../../src/dashboard/lastSeen.ts';
import { historyWaitMs, isLatestRequest, sendHistoryRequest } from '../../src/replay.ts';
import type { FeedEvent, Task } from '../../src/types.ts';
import { activity, conflict, decision, intent, plan } from './fixtures.ts';

const hide = (at: number, connected = true): AwayAction => ({ type: 'hide', at, connected });
const show = (at: number): AwayAction => ({ type: 'show', at });
const drop = (at: number): AwayAction => ({ type: 'drop', at });
/** On screen from one moment to another, as the hook's timer reports it. */
const watch = (from: number, to: number): AwayAction[] =>
  Array.from({ length: Math.floor((to - from) / 15) }, (_, i) => ({ type: 'tick', at: from + 15 * (i + 1) }));
const away = (...actions: AwayAction[]) => actions.reduce(reduceAway, NOT_AWAY);

const log = (...actions: SessionLogAction[]) => actions.reduce(reduceSessionLog, createSessionLog());
const WINDOW: AwayWindow = { from: 1000, to: 2000, partial: false, closed: false };
const NOW: RecapContext = { held: [], conflicts: [], intents: {}, me: '', unpushed: [], tasks: {}, nowSeconds: 2000 };

test('an absence of a minute or more is recapped, a shorter one is not', () => {
  assert.deepEqual(away(hide(1000), show(1060)).window, { from: 1000, to: 1060, partial: false, closed: false });
  assert.equal(away(hide(1000), show(1059)).window, null);
});

test('glancing at the tab extends an unread recap instead of replacing it', () => {
  const glanced = away(hide(1000), show(2000), hide(2010), show(2020));
  assert.deepEqual(glanced.window, { from: 1000, to: 2020, partial: false, closed: false });
});

test('a later absence starts a new recap, and a later short one keeps the old', () => {
  assert.deepEqual(away(hide(1000), show(2000), ...watch(2000, 2300), hide(2300), show(2900)).window, {
    from: 2300,
    to: 2900,
    partial: false,
    closed: false,
  });
  assert.deepEqual(away(hide(1000), show(2000), ...watch(2000, 2300), hide(2300), show(2310)).window, WINDOW);
});

test('a dismissed recap is gone, even when leaving again at once', () => {
  assert.equal(away(hide(1000), show(2000), { type: 'dismiss' }, hide(2001), show(2010)).window, null);
});

test('a dropped connection marks the recap partial', () => {
  assert.equal(away(hide(1000), drop(1500), show(2000)).window?.partial, true);
  assert.equal(away(hide(1000, false), show(2000)).window?.partial, true);
  // Noticed just after waking up.
  assert.equal(away(hide(1000), show(2000), drop(2005)).window?.partial, true);
  // Long after coming back: nothing to do with the absence.
  assert.equal(away(hide(1000), show(2000), drop(2100)).window?.partial, false);
  // One absence's drop does not carry over to the next.
  assert.equal(away(hide(1000), drop(1010), show(1020), ...watch(1020, 3000), hide(3000), show(4000)).window?.partial, false);
});

test('a computer that slept with the tab on screen was away', () => {
  const awake = [show(1000), ...watch(940, 1000)];
  const slept = { from: 1000, to: 5000, partial: true, closed: false };
  assert.equal(away(...awake).window, null);
  assert.deepEqual(away(...awake, { type: 'tick', at: 5000 }).window, slept);
  // On waking, the browser may report the tab hidden before any timer runs.
  const woke = away(...awake, hide(5000));
  assert.deepEqual([woke.window, woke.seenAt], [slept, 5000]);
  assert.deepEqual(reduceAway(woke, show(5005)).window, { ...slept, to: 5005 });
  // A timer that runs a little late is not sleep.
  assert.equal(away(...awake, { type: 'tick', at: 1040 }).window, null);
});

// --- reopened tabs ----------------------------------------------------------

const CLOSED: AwayWindow = { from: 1000, to: 2000, partial: true, closed: true };

test('a reopened tab was away since this browser last saw the room', () => {
  assert.deepEqual(restoreAway({ at: 1000, unread: null }, 2000, true).window, CLOSED);
  assert.equal(restoreAway({ at: 1000, unread: null }, 1010, true).window, null);
  assert.equal(restoreAway(null, 2000, true).window, null, 'a first visit missed nothing');
});

test('a reload keeps an unread recap, extended only if it follows at once', () => {
  const unread = { from: 1000, to: 2000 };
  assert.deepEqual(restoreAway({ at: 2030, unread }, 2032, true).window, { ...CLOSED, to: 2032 });
  assert.deepEqual(restoreAway({ at: 5000, unread }, 5002, true).window, CLOSED);
  assert.deepEqual(restoreAway({ at: 5000, unread }, 9000, true).window, { ...CLOSED, from: 5000, to: 9000 });
});

test('a tab opened in the background is away until it is shown', () => {
  const opened = restoreAway({ at: 1000, unread: null }, 1500, false);
  assert.equal(opened.window, null);
  assert.deepEqual(reduceAway(opened, show(2000)).window, CLOSED);
  assert.deepEqual(reduceAway(restoreAway(null, 1000, false), show(2000)).window, WINDOW);
});

test('without history a reopened tab recaps only what it saw itself', () => {
  const noHistory = (openedAt: number): AwayAction => ({ type: 'no-history', openedAt });
  const reopened = restoreAway({ at: 1000, unread: null }, 2000, true);
  assert.equal(reduceAway(reopened, noHistory(2000)).window, null);
  // Opened in the background at 1200, shown at 2000.
  const background = reduceAway(restoreAway({ at: 1000, unread: null }, 1200, false), show(2000));
  assert.deepEqual(reduceAway(background, noHistory(1200)).window, { ...CLOSED, from: 1200, closed: false });
  // A tab that was open throughout keeps its recap.
  const dropped = away(hide(1000), drop(1500), show(2000));
  assert.equal(reduceAway(dropped, noHistory(500)), dropped);
});

test('last seen survives storage, and junk in it is ignored', () => {
  assert.deepEqual(parseLastSeen('{"at":5,"unread":{"from":1,"to":2}}'), { at: 5, unread: { from: 1, to: 2 } });
  assert.deepEqual(parseLastSeen('{"at":5}'), { at: 5, unread: null });
  assert.deepEqual(parseLastSeen('{"at":5,"unread":{"from":3,"to":2}}'), { at: 5, unread: null });
  for (const junk of [null, '', 'x', 'null', '7', '{}', '{"at":"5"}', '{"at":-1}']) {
    assert.equal(parseLastSeen(junk), null, String(junk));
  }
  // No window here at all, as when a browser blocks storage.
  assert.doesNotThrow(() => saveLastSeen('ABCD2345', { at: 5, unread: null }));
  assert.equal(loadLastSeen('ABCD2345'), null);
});

// --- live log or history ----------------------------------------------------

test('a tab that received everything never needs history', () => {
  const live = log(activity('ada', 1500, ['a.ts']));
  const history = foldHistory([activity('sam', 900, ['b.ts'])], WINDOW);
  assert.deepEqual(recapSource(WINDOW, live, history), { log: live, partial: false });
});

test('history that reaches back before the absence is complete', () => {
  const history = foldHistory([activity('ada', 1500, ['b.ts']), activity('ada', 900, ['a.ts'])], CLOSED);
  assert.equal(history.complete, true);
  assert.deepEqual(recapSource(CLOSED, createSessionLog(), history), { log: history.log, partial: false });
  // Extended since it was fetched: true again once the next answer is in.
  assert.equal(recapSource({ ...CLOSED, to: 2050 }, createSessionLog(), history)?.partial, true);
});

test('history that starts later is not, whatever old times it carries', () => {
  const settings = { type: 'room_settings', timestamp: 10 } as unknown as FeedEvent;
  const history = foldHistory([settings, activity('ada', 1500, ['a.ts'])], CLOSED);
  assert.equal(history.complete, false);
  assert.equal(recapSource(CLOSED, createSessionLog(), history)?.partial, true);
});

test('a closed tab without history shows nothing, a dropped one what it saw', () => {
  const live = log(activity('ada', 1500, ['a.ts']));
  assert.equal(recapSource(CLOSED, live, null), null);
  const dropped = { ...CLOSED, closed: false };
  assert.deepEqual(recapSource(dropped, live, null), { log: live, partial: true });
  // The relay restarted while away: it knows less than this tab does.
  const thin = foldHistory([], dropped);
  assert.equal(recapSource(dropped, live, thin)?.log, live);
  // An answer for another absence.
  assert.equal(recapSource(CLOSED, live, { ...thin, from: 1 }), null);
});

test('history events with unsafe names are dropped', () => {
  const history = foldHistory([activity('__proto__', 1500, ['a.ts']), activity('ada', 1500, ['a.ts'])], CLOSED);
  assert.deepEqual(history.log.touches.map((t) => t.user_id), ['ada']);
});

test('an intent stated before the log begins still describes the work', () => {
  const touched = log(activity('ada', 1500, ['a.ts']));
  const at = (timestamp: number) =>
    buildRecap(touched, WINDOW, { ...NOW, intents: { ada: { prompt: 'Add login', timestamp } } })?.people[0].intent;
  assert.equal(at(500), 'Add login');
  assert.equal(at(2500), null, 'stated after the absence');
});

test('replay and the recap share the relay\'s request budget', () => {
  const sent: string[] = [];
  const ws = { send: (data: string) => void sent.push(data) } as Pick<WebSocket, 'send'>;
  assert.equal(historyWaitMs(50_000), 0);
  const first = sendHistoryRequest(ws, 1234, 50_000);
  assert.deepEqual(JSON.parse(sent[0]), { type: 'history_request', since: 1234 });
  assert.equal(historyWaitMs(53_000), 7_000);
  assert.equal(historyWaitMs(60_000), 0);
  assert.ok(isLatestRequest(first));
  const second = sendHistoryRequest(ws, 0, 60_000);
  assert.ok(!isLatestRequest(first) && isLatestRequest(second) && !isLatestRequest(null));
});

// --- the recap itself -------------------------------------------------------

test('only what happened during the absence is counted', () => {
  const recap = buildRecap(
    log(
      activity('ada', 999, ['before.ts']),
      activity('ada', 1000, ['a.ts']),
      activity('ada', 2000, ['b.ts', 'a.ts']),
      activity('ada', 2001, ['after.ts']),
      decision('sam', 900, 'a.ts', 'block'),
      decision('sam', 2100, 'a.ts', 'block'),
    ),
    WINDOW,
    NOW,
  );
  assert.equal(recap?.edits, 3);
  assert.equal(recap?.files, 2);
  assert.deepEqual(recap?.collisions, []);
  assert.deepEqual([...(recap?.people[0].files ?? [])].sort(), ['a.ts', 'b.ts']);
});

test('nothing during the absence means no recap', () => {
  assert.equal(buildRecap(createSessionLog(), WINDOW, NOW), null);
  assert.equal(buildRecap(log(activity('ada', 500, ['a.ts'])), WINDOW, { ...NOW }), null);
});

test('people are listed by edits, with their latest intent of the absence', () => {
  const recap = buildRecap(
    log(
      intent('sam', 1001, 'Tidy cookies'),
      activity('sam', 1100, ['x.ts']),
      activity('ada', 1100, ['a.ts']),
      intent('sam', 1200, 'Fix login'),
      activity('sam', 1300, ['y.ts']),
    ),
    WINDOW,
    NOW,
  );
  assert.deepEqual(
    recap?.people.map((p) => [p.user_id, p.edits, p.intent]),
    [
      ['sam', 2, 'Fix login'],
      ['ada', 1, null],
    ],
  );
});

test('repeats fold together, and what is still active comes first', () => {
  const recap = buildRecap(
    log(
      decision('sam', 1100, 'src/login.ts', 'block'),
      decision('sam', 1200, 'src/login.ts', 'block'),
      decision('raj', 1300, 'src/api.ts', 'warn'),
      decision('lin', 1900, 'src/room.ts', 'block'),
      conflict(['ada', 'lin'], 1400, 'src/format.ts'),
    ),
    WINDOW,
    { ...NOW, held: [{ decision_id: 'd-sam-1200' }], conflicts: [{ users: ['lin', 'ada'], file_path: 'src/format.ts' }] },
  );
  assert.ok(recap);
  assert.deepEqual(
    recap.collisions.map((c) => [collisionText(c), c.active]),
    [
      ['sam was held twice on login.ts', true],
      ['ada and lin overlapped on format.ts', true],
      ['lin was held on room.ts', false],
      ['raj was warned about api.ts', false],
    ],
  );
  assert.equal(recapSummary(recap), '3 held edits, 1 overlap and 1 warning.');
});

test('a conflict that began before the absence and went on counts', () => {
  const recap = buildRecap(
    log(conflict(['ada', 'sam'], 950, 'a.ts'), conflict(['ada', 'sam'], 1050, 'a.ts')),
    WINDOW,
    NOW,
  );
  assert.equal(recap?.overlaps, 1);
});

test('plans declared while away are listed until they expire', () => {
  const planned = log(plan('lin', 1500, ['server/room.py'], 1500));
  const recap = buildRecap(planned, WINDOW, NOW);
  assert.ok(recap);
  assert.equal(planText(recap.plans[0]), 'lin plans to change room.py');
  assert.equal(recapSummary(recap), '1 new plan.');
  assert.equal(buildRecap(planned, WINDOW, { ...NOW, nowSeconds: 3000 }), null);
});

test('a log that dropped part of the absence is marked partial', () => {
  const files = Array.from({ length: MAX_TOUCHES }, (_, i) => `f${i}.ts`);
  const full = log(activity('ada', 1100, ['lost.ts']), activity('ada', 1500, files));
  assert.equal(buildRecap(full, WINDOW, NOW)?.partial, true);
  assert.equal(buildRecap(log(activity('ada', 1500, ['a.ts'])), WINDOW, NOW)?.partial, false);
});

test('wording', () => {
  assert.equal(fileList(['src/a.ts']), 'a.ts');
  assert.equal(fileList(['src/a.ts', 'b.ts']), 'a.ts and b.ts');
  assert.equal(fileList(['a.ts', 'b.ts', 'c.ts', 'd.ts']), 'a.ts, b.ts and 2 more');
  assert.equal(personText({ user_id: 'ada', edits: 1, files: ['a.ts'], intent: null }), 'ada made 1 edit in a.ts');
  const recap = buildRecap(log(activity('ada', 1500, ['a.ts'])), WINDOW, NOW);
  assert.ok(recap);
  assert.equal(recapSummary(recap), '1 agent made 1 edit in 1 file. Nothing collided.');
});

// --- what affects you -------------------------------------------------------

const recapFor = (me: string, actions: SessionLogAction[], context: Partial<RecapContext> = {}) => {
  const recap = buildRecap(log(...actions), WINDOW, { ...NOW, me, ...context });
  assert.ok(recap);
  return recap;
};
const yours = (...args: Parameters<typeof recapFor>) => recapFor(...args).forYou?.map((item) => item.text);

test('without a name nothing is singled out', () => {
  const recap = recapFor('', [activity('lin', 1100, ['a.py']), decision('sam', 1200, 'a.py', 'block')]);
  assert.equal(recap.forYou, null);
  assert.equal(recap.collisions.length, 1);
});

test('someone changed a file you edited before them, not after', () => {
  const mine = activity('ada', 500, ['src/room.py']);
  const theirs = activity('lin', 1100, ['src/room.py', 'src/other.py']);
  assert.deepEqual(yours('ada', [mine, theirs]), ['lin changed room.py, which you edited earlier']);
  assert.deepEqual(yours('ada', [theirs, activity('ada', 1200, ['src/room.py'])]), []);
  // Your own second agent is not someone else.
  assert.deepEqual(yours('ada', [mine, activity('ada-codex', 1100, ['src/room.py'])]), []);
});

test('unpushed changes count even when the log does not show the edit', () => {
  const recap = recapFor('ada', [activity('lin', 1100, ['src/room.py'])], { unpushed: [{ path: 'src/room.py' }] });
  assert.deepEqual(recap.forYou?.map((item) => item.text), ['lin changed room.py, where you have unpushed changes']);
});

test('holds are told from your side', () => {
  const waiting = decision('sam', 1100, 'login.ts', 'block');
  assert.deepEqual(yours('ada', [waiting]), ['sam was held by your edit to login.ts']);
  const live = recapFor('ada', [waiting], { held: [waiting] });
  assert.deepEqual(live.forYou?.map(({ text, active, still }) => [text, active, still]), [
    ['sam is waiting for your edit to login.ts', true, ''],
  ]);
  const held = decision('ada-codex', 1100, 'login.ts', 'block', { others: ['lin'] });
  const mine = recapFor('ada', [held], { held: [held] });
  assert.deepEqual(mine.forYou?.map(({ text, active, still }) => [text, active, still]), [
    ['Your edit to login.ts was held by lin', true, 'still held'],
  ]);
});

test('an edit made after a hold is news, the finished hold hardly is', () => {
  const mine = activity('ada', 500, ['room.py', 'b.py']);
  const events = [
    mine,
    decision('lin', 1100, 'room.py', 'block'),
    activity('lin', 1200, ['room.py']),
    decision('ada', 1300, 'z.py', 'block', { others: ['raj'] }),
    plan('raj', 1400, ['b.py'], 3000),
  ];
  assert.deepEqual(yours('ada', events), [
    'lin changed room.py, which you edited earlier',
    'Your edit to z.py was held by raj',
    'raj plans to change b.py, which you worked on',
    'lin was held by your edit to room.py',
  ]);
});

test('overlaps name the others, or both of your agents', () => {
  assert.deepEqual(yours('ada', [conflict(['ada', 'sam'], 1100, 'a.py')]), ['You and sam overlapped on a.py']);
  assert.deepEqual(yours('ada', [conflict(['ada', 'ada-codex'], 1100, 'a.py')]), [
    'Your agents ada and ada-codex overlapped on a.py',
  ]);
});

test('what affects you is told once, most pressing first', () => {
  const held = decision('sam', 1100, 'login.ts', 'block');
  const recap = recapFor(
    'ada',
    [
      activity('ada', 500, ['login.ts', 'room.py']),
      activity('sam', 1050, ['login.ts']),
      held,
      activity('lin', 1300, ['room.py']),
      conflict(['lin', 'raj'], 1400, 'b.py'),
      plan('raj', 1500, ['room.py', 'z.py']),
    ],
    { held: [held] },
  );
  assert.deepEqual(recap.forYou?.map((item) => item.text), [
    'sam is waiting for your edit to login.ts',
    'lin changed room.py, which you edited earlier',
    'raj plans to change room.py, which you worked on',
  ]);
  assert.deepEqual(recap.collisions.map(collisionText), ['lin and raj overlapped on b.py']);
  assert.deepEqual(recap.plans, []);
});

test('your own line says you, and which agent', () => {
  const person = { user_id: 'ada', edits: 1, files: ['a.py'], intent: null };
  assert.equal(personText(person, 'ada'), 'You made 1 edit in a.py');
  assert.equal(personText({ ...person, user_id: 'ada-codex' }, 'ada'), 'You (ada-codex) made 1 edit in a.py');
  assert.equal(personText(person, 'lin'), 'ada made 1 edit in a.py');
});

// --- details and the copied text --------------------------------------------

test('a line opens onto the latest edit of each file it names', () => {
  const session = log(
    activity('lin', 900, ['src/room.py']),
    activity('lin', 1100, ['src/room.py', 'src/b.py']),
    activity('sam', 1150, ['src/room.py']),
    activity('lin', 1200, ['src/room.py']),
    activity('lin', 2500, ['src/room.py']),
  );
  const edits = editsBehind(session, { users: ['lin'], files: ['src/b.py', 'src/room.py', 'src/none.py'], until: 2000 });
  assert.deepEqual(edits.map((e) => [e.user_id, e.file_path, e.timestamp]), [
    ['lin', 'src/b.py', 1100],
    ['lin', 'src/room.py', 1200],
  ]);
});

test('a collision opens onto both sides and why, also from before the absence', () => {
  const actions = [
    activity('ada', 900, ['login.ts']),
    decision('sam', 1100, 'login.ts', 'block', { reason: 'older' }),
    decision('sam', 1300, 'login.ts', 'block', { reason: 'ada is editing login()' }),
    activity('sam', 1350, ['login.ts']),
  ];
  const [collision] = recapFor('', actions).collisions;
  const detail = collisionDetail(collision);
  assert.equal(detail.reason, 'ada is editing login()');
  assert.deepEqual(editsBehind(log(...actions), detail).map((e) => [e.user_id, e.timestamp]), [
    ['sam', 1350],
    ['ada', 900],
  ]);
  const yourHold = recapFor('ada', actions).forYou?.find((item) => item.kind === 'block');
  assert.deepEqual(yourHold?.detail, detail);
});

test('the copied text names everyone and says what is still open', () => {
  const held = decision('sam', 1300, 'src/login.ts', 'block');
  const recap = recapFor(
    '',
    [
      intent('ada', 1050, 'Add OAuth\n  login'),
      activity('ada', 1100, ['src/login.ts']),
      held,
      conflict(['lin', 'raj'], 1400, 'b.py'),
      plan('raj', 1500, ['room.py'], 3000),
    ],
    { held: [held] },
  );
  assert.equal(
    recapText({ ...recap, partial: true }, 'What our agents did'),
    [
      'What our agents did',
      '1 agent made 1 edit in 1 file. 1 held edit and 1 overlap.',
      '',
      'Who did what',
      '- ada made 1 edit in login.ts: Add OAuth login',
      '',
      'Collisions',
      '- sam was held on login.ts (still held)',
      '- lin and raj overlapped on b.py',
      '',
      'Coming up',
      '- raj plans to change room.py: refactor auth',
      '',
      'This may be incomplete.',
    ].join('\n'),
  );
});

test('the copied text cuts long prompts and long lists, and skips empty parts', () => {
  const warned = ['sam', 'lin', 'raj', 'mo', 'kim', 'bo', 'al'];
  const text = recapText(
    recapFor('', [
      intent('ada', 1050, 'x'.repeat(500)),
      activity('ada', 1100, ['a']),
      ...warned.map((user, i) => decision(user, 1200 + i, 'a', 'warn')),
    ]),
    'T',
  );
  assert.match(text, /: x{120}…\n/);
  assert.match(text, /- 2 more$/);
  assert.doesNotMatch(text, /Coming up|incomplete/);
});

// --- how close a change came ------------------------------------------------

/** One edit to one file, in the named definitions. */
const editOf = (user: string, at: number, file: string, symbols: string[]) =>
  activity(user, at, [], { changes: [{ file_path: file, diff: '+x', symbols }] });

test('a change to the same function names it, one elsewhere in the file ranks low', () => {
  const recap = recapFor('ada', [
    editOf('ada', 500, 'auth/login.ts', ['login']),
    editOf('ada', 510, 'room.py', ['Room.join']),
    editOf('sam', 1100, 'auth/login.ts', ['login', 'logout']),
    editOf('lin', 1200, 'room.py', ['Room.leave']),
    editOf('raj', 1300, 'room.py', ['Room']),
    activity('mo', 1400, ['room.py']),
    decision('ada', 1500, 'z.py', 'warn', { others: ['raj'] }),
  ]);
  assert.deepEqual(recap.forYou?.map(({ kind, text }) => [kind, text]), [
    ['change', 'raj changed Room in room.py, which you edited earlier'],
    ['change', 'sam changed login in login.ts, which you edited earlier'],
    ['change', 'mo changed room.py, which you edited earlier'],
    ['warn', 'You were warned about z.py'],
    ['elsewhere', 'lin changed other parts of room.py, which you edited earlier'],
  ]);
});

test('unpushed changes say which functions, or that it may be the whole file', () => {
  const theirs = editOf('lin', 1100, 'room.py', ['join']);
  const text = (symbols?: string[]) => yours('ada', [theirs], { unpushed: [{ path: 'room.py', symbols }] });
  assert.deepEqual(text(['join']), ['lin changed join in room.py, where you have unpushed changes']);
  assert.deepEqual(text(['leave']), ['lin changed other parts of room.py, where you have unpushed changes']);
  assert.deepEqual(text([]), ['lin changed room.py, where you have unpushed changes']);
});

test('imports alone are no shared ground, and loose code could be anywhere', () => {
  const both = (mine: string[], theirs: string[]) =>
    yours('ada', [editOf('ada', 500, 'a.py', mine), editOf('lin', 1100, 'a.py', theirs)]);
  assert.deepEqual(both(['<imports>'], ['<imports>']), ['lin changed other parts of a.py, which you edited earlier']);
  assert.deepEqual(both(['join'], ['<module>']), ['lin changed a.py, which you edited earlier']);
});

test('the closest of several edits to a file decides, and a function only you edited later does not count', () => {
  const mine = editOf('ada', 500, 'a.py', ['join']);
  assert.deepEqual(yours('ada', [mine, editOf('lin', 1100, 'a.py', ['join']), editOf('lin', 1200, 'a.py', ['leave'])]), [
    'lin changed join in a.py, which you edited earlier',
  ]);
  assert.deepEqual(yours('ada', [mine, editOf('lin', 1100, 'a.py', ['leave']), editOf('ada', 1200, 'a.py', ['leave'])]), [
    'lin changed other parts of a.py, which you edited earlier',
  ]);
});

// --- less noise -------------------------------------------------------------

test('the same people colliding over several files are one line', () => {
  const live = conflict(['sam', 'lin'], 1500, 'd.py');
  const recap = recapFor(
    '',
    [
      conflict(['lin', 'sam'], 1100, 'a.py'),
      conflict(['sam', 'lin'], 1200, 'b.py'),
      conflict(['sam', 'lin'], 1300, 'c.py'),
      conflict(['raj', 'lin'], 1400, 'a.py'),
      live,
    ],
    { conflicts: [live] },
  );
  assert.deepEqual(recap.collisions.map((c) => [collisionText(c), c.active]), [
    ['sam and lin overlapped on d.py', true],
    ['raj and lin overlapped on a.py', false],
    ['sam and lin overlapped 3 times on c.py, b.py and 1 more', false],
  ]);
  assert.equal(recap.overlaps, 5, 'the summary still counts each one');
  assert.deepEqual(collisionDetail(recap.collisions[2]).files, ['c.py', 'b.py', 'a.py']);
});

test("someone held by you and by others is not all put on you", () => {
  const recap = recapFor('ada', [
    decision('sam', 1100, 'a.py', 'block', { others: ['ada'] }),
    decision('sam', 1200, 'b.py', 'block', { others: ['ada'] }),
    decision('sam', 1300, 'c.py', 'block', { others: ['raj'] }),
  ]);
  assert.deepEqual(recap.forYou?.map((item) => item.text), ['sam was held twice by your edits to b.py and a.py']);
  assert.deepEqual(recap.collisions.map(collisionText), ['sam was held on c.py']);
});

// --- a stretch of time picked by hand ---------------------------------------

test('a picked range needs history only for the time before this tab', () => {
  const now = new Date(2026, 5, 10, 15, 30).getTime() / 1000;
  assert.deepEqual(rangeWindow('hour', now, now - 7200), { from: now - 3600, to: now, partial: false, closed: false });
  assert.deepEqual(rangeWindow('hour', now, now - 60), { from: now - 3600, to: now, partial: true, closed: true });
  const midnight = new Date(2026, 5, 10).getTime() / 1000;
  assert.equal(rangeWindow('today', now, now).from, midnight);
});

test('without history a picked range covers what the tab saw', () => {
  const window = rangeWindow('hour', 10_000, 9000);
  const clipped = clipRange(window, 9000);
  assert.deepEqual(clipped, { from: 9000, to: 10_000, partial: true, closed: false });
  assert.equal(clipRange(clipped, 9500), clipped, 'only once');
  // Reconnected after the range was picked.
  assert.equal(clipRange(window, 11_000).from, 10_000);
});

// --- tasks ------------------------------------------------------------------

test('tasks alone are worth a recap, and a task ready for you comes to you', () => {
  const task = (id: string, fields: Partial<Task>): Task => ({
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
  });
  const tasks = {
    T1: task('T1', { status: 'done', claimer: 'lin', updated_at: 1500, landing: 'pr' }),
    T2: task('T2', { depends_on: ['T3'], suggested_for: 'ada' }),
    T3: task('T3', { status: 'done', claimer: 'sam', updated_at: 1600 }),
  };
  const news = [editOf('ada', 500, 'a.py', ['f']), editOf('lin', 1100, 'a.py', ['f'])];
  assert.deepEqual(yours('ada', news, { tasks }), [
    'T2 is ready for you: do T2',
    'lin changed f in a.py, which you edited earlier',
  ]);
  const recap = recapFor('ada', [], { tasks });
  assert.deepEqual(recap.forYou?.map((item) => item.text), ['T2 is ready for you: do T2']);
  assert.equal(recapSummary(recap), '2 tasks finished.');
  assert.match(
    recapText(recap, 'T'),
    /\nTasks\n- sam finished T3: do T3\n- lin finished T1: do T1 \(not landed yet\)$/,
  );
  const added = recapFor('', [], { tasks: { T9: task('T9', { created_at: 1500 }) } });
  assert.equal(recapSummary(added), 'No edits, but the task list changed.');
});
