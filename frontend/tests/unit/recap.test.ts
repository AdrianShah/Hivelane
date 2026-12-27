/**
 * "While you were away": which absences count, and what the recap says.
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  NOT_AWAY,
  buildRecap,
  collisionText,
  fileList,
  personText,
  planText,
  recapSummary,
  reduceAway,
  type AwayAction,
  type AwayWindow,
  type RecapContext,
} from '../../src/dashboard/recap.ts';
import {
  MAX_TOUCHES,
  createSessionLog,
  reduceSessionLog,
  type SessionLogAction,
} from '../../src/dashboard/sessionLog.ts';
import { activity, conflict, decision, intent, plan } from './fixtures.ts';

const hide = (at: number, connected = true): AwayAction => ({ type: 'hide', at, connected });
const show = (at: number): AwayAction => ({ type: 'show', at });
const drop = (at: number): AwayAction => ({ type: 'drop', at });
const away = (...actions: AwayAction[]) => actions.reduce(reduceAway, NOT_AWAY);

const log = (...actions: SessionLogAction[]) => actions.reduce(reduceSessionLog, createSessionLog());
const WINDOW: AwayWindow = { from: 1000, to: 2000, partial: false };
const NOW: RecapContext = { held: [], conflicts: [], nowSeconds: 2000 };

test('an absence of a minute or more is recapped, a shorter one is not', () => {
  assert.deepEqual(away(hide(1000), show(1060)).window, { from: 1000, to: 1060, partial: false });
  assert.equal(away(hide(1000), show(1059)).window, null);
});

test('glancing at the tab extends an unread recap instead of replacing it', () => {
  const glanced = away(hide(1000), show(2000), hide(2010), show(2020));
  assert.deepEqual(glanced.window, { from: 1000, to: 2020, partial: false });
});

test('a later absence starts a new recap, and a later short one keeps the old', () => {
  assert.deepEqual(away(hide(1000), show(2000), hide(2300), show(2900)).window, {
    from: 2300,
    to: 2900,
    partial: false,
  });
  assert.deepEqual(away(hide(1000), show(2000), hide(2300), show(2310)).window, WINDOW);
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
  assert.equal(away(hide(1000), drop(1010), show(1020), hide(3000), show(4000)).window?.partial, false);
});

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
