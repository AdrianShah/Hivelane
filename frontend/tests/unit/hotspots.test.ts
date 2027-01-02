/**
 * "Conflict hotspots": what counts as one clash, which files make the list
 * and in what order, what is suggested, and how far back the count reaches.
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  clashText,
  findHotspots,
  hotspotSource,
  outcomeText,
  pairsText,
} from '../../src/dashboard/hotspots.ts';
import { foldHistory } from '../../src/dashboard/recapHistory.ts';
import {
  MAX_TIMELINE,
  createSessionLog,
  reduceSessionLog,
  type SessionLogAction,
} from '../../src/dashboard/sessionLog.ts';
import type { ActivityUpdate } from '../../src/types.ts';
import { activity, conflict, decision } from './fixtures.ts';

const log = (...actions: SessionLogAction[]) => actions.reduce(reduceSessionLog, createSessionLog());
const spotsIn = (...actions: SessionLogAction[]) => findHotspots([log(...actions)], 0, 100_000);
/** An edit that says which functions it touched. */
const edit = (user: string, at: number, file: string, ...symbols: string[]): ActivityUpdate =>
  activity(user, at, [], { changes: [{ file_path: file, diff: '+x', symbols }] });
/** `count` separate holds of `user` by ada, ten minutes apart. */
const holds = (user: string, file: string, count: number, from = 1000) =>
  Array.from({ length: count }, (_, i) => decision(user, from + i * 600, file, 'block'));

test('one collision does not make a hotspot, two do', () => {
  assert.deepEqual(spotsIn(...holds('sam', 'a.ts', 1)), []);
  assert.equal(spotsIn(...holds('sam', 'a.ts', 2))[0].clashes.length, 2);
});

test('a busy file without collisions is no hotspot', () => {
  assert.deepEqual(spotsIn(...Array.from({ length: 50 }, (_, i) => activity('ada', 1000 + i, ['a.ts']))), []);
});

test('a hold, its retries, the overlap and the other side’s warning are one clash', () => {
  const [spot] = spotsIn(
    decision('sam', 1000, 'a.ts', 'warn'),
    decision('sam', 1060, 'a.ts', 'block'),
    decision('sam', 1150, 'a.ts', 'block'),
    conflict(['ada', 'sam'], 1200, 'a.ts'),
    decision('ada', 1300, 'a.ts', 'warn', { others: ['sam'] }),
    ...holds('sam', 'a.ts', 1, 9000),
  );
  assert.equal(spot.clashes.length, 2);
  assert.deepEqual([spot.held, spot.overlapped, spot.warned], [2, 0, 0]);
  const first = spot.clashes[1];
  assert.deepEqual([first.from, first.to, first.kind], [1000, 1300, 'block']);
  assert.equal(clashText(first), 'sam was held, with ada in the file');
});

test('other people in the same file at the same time are another clash', () => {
  const [spot] = spotsIn(decision('sam', 1000, 'a.ts', 'block'), conflict(['lin', 'raj'], 1010, 'a.ts'));
  assert.equal(spot.clashes.length, 2);
  assert.equal(outcomeText(spot), '1 held, 1 overlapped');
});

test('the same people in another file are another clash', () => {
  assert.deepEqual(spotsIn(decision('sam', 1000, 'a.ts', 'block'), decision('sam', 1001, 'b.ts', 'block')), []);
});

test('holds and overlaps outrank any number of warnings', () => {
  const warnings = Array.from({ length: 6 }, (_, i) => decision('raj', 1000 + i * 600, 'noisy.ts', 'warn'));
  const spots = spotsIn(...warnings, ...holds('sam', 'real.ts', 2), ...holds('lin', 'worst.ts', 3));
  assert.deepEqual(
    spots.map((s) => s.file),
    ['worst.ts', 'real.ts', 'noisy.ts'],
  );
  assert.equal(outcomeText(spots[2]), '6 only warned');
});

test('it says who clashed with whom, most often first', () => {
  const [spot] = spotsIn(
    ...holds('sam', 'a.ts', 2),
    conflict(['lin', 'ada'], 5000, 'a.ts'),
    conflict(['raj', 'mo'], 6000, 'a.ts'),
  );
  assert.equal(pairsText(spot), 'ada and sam (2), ada and lin (1), 1 other pair');
});

test('only the chosen time counts, with a clash that reaches into it', () => {
  const events = log(...holds('sam', 'a.ts', 3), conflict(['ada', 'lin'], 2900, 'a.ts'), conflict(['ada', 'lin'], 3010, 'a.ts'));
  assert.equal(findHotspots([events], 0, 9999)[0].clashes.length, 4);
  assert.deepEqual(findHotspots([events], 2201, 9999), []);
  assert.equal(findHotspots([events], 2200, 9999)[0].clashes.length, 2);
});

test('functions edited around half of the clashes are named', () => {
  const [spot] = spotsIn(
    ...holds('sam', 'a.ts', 3),
    edit('ada', 990, 'a.ts', 'request', '<imports>'),
    edit('ada', 1590, 'a.ts', 'request', 'retry'),
    edit('ada', 5000, 'a.ts', 'parse'),
    edit('ada', 5001, 'a.ts', 'parse'),
  );
  assert.deepEqual(spot.symbols, ['request']);
});

test('suggests letting whoever made most of the edits finish', () => {
  const [spot] = spotsIn(
    ...holds('sam', 'src/a.ts', 2),
    ...Array.from({ length: 5 }, (_, i) => activity('ada', 1000 + i, ['src/a.ts'])),
    activity('sam', 2000, ['src/a.ts']),
  );
  assert.equal(spot.suggestion, 'Let ada finish a.ts first: 5 of its 6 edits are theirs.');
});

test('someone who is held every time never got to edit: the other should finish', () => {
  const [spot] = spotsIn(
    ...holds('raj', 'a.ts', 4),
    ...Array.from({ length: 4 }, (_, i) => activity('ada', 990 + i * 600, ['a.ts'])),
  );
  assert.equal(spot.suggestion, 'Let ada finish a.ts first: all 4 edits are theirs.');
});

test('suggests taking turns when both change the same function', () => {
  const [spot] = spotsIn(
    ...holds('sam', 'a.ts', 3),
    edit('ada', 1000, 'a.ts', 'Room'),
    edit('sam', 2000, 'a.ts', 'Room.join'),
  );
  assert.equal(spot.suggestion, 'ada and sam both change Room: do one after the other.');
});

test('suggests a split when they work on different functions, but not over two clashes', () => {
  const edits = [edit('ada', 1000, 'a.ts', 'request'), edit('sam', 2000, 'a.ts', 'retry')];
  assert.equal(
    spotsIn(...holds('sam', 'a.ts', 3), ...edits)[0].suggestion,
    'Split a.ts: ada works on request, sam on retry.',
  );
  assert.equal(spotsIn(...holds('sam', 'a.ts', 2), ...edits)[0].suggestion, null);
});

test('suggests nothing without a clear pattern', () => {
  // No edits at all, edits that name no function, and an owner who is not in the clashes.
  assert.equal(spotsIn(...holds('sam', 'a.ts', 3))[0].suggestion, null);
  assert.equal(
    spotsIn(...holds('sam', 'a.ts', 3), edit('ada', 1000, 'a.ts', 'request'), edit('sam', 2000, 'a.ts'))[0].suggestion,
    null,
  );
  const lins = Array.from({ length: 9 }, (_, i) => activity('lin', 1000 + i, ['a.ts']));
  assert.equal(spotsIn(...holds('sam', 'a.ts', 3), ...lins)[0].suggestion, null);
});

test('names nobody when the clashes are between changing people', () => {
  const people = ['ada', 'lin', 'raj', 'sam'];
  const [spot] = spotsIn(
    conflict(['ada', 'lin'], 1000, 'a.ts'),
    conflict(['raj', 'sam'], 2000, 'a.ts'),
    conflict(['lin', 'sam'], 3000, 'a.ts'),
    ...people.map((user, i) => edit(user, 1000 + i, 'a.ts', 'request')),
  );
  assert.equal(spot.clashes.length, 3);
  assert.equal(spot.suggestion, null);
});

test('what both the history and the tab saw counts once', () => {
  const early = holds('sam', 'a.ts', 2);
  const seenByBoth = conflict(['ada', 'sam'], 5000, 'a.ts');
  // The tab saw only the end of an overlap the history has from the start.
  const history = foldHistory([...early, seenByBoth, conflict(['ada', 'sam'], 5060, 'a.ts')], { from: 0, to: 5100 });
  const live = log(conflict(['ada', 'sam'], 5060, 'a.ts'), conflict(['ada', 'sam'], 5150, 'a.ts'));
  const [spot] = findHotspots([history.log, live], 0, 9999);
  assert.equal(spot.clashes.length, 3);
  assert.deepEqual([spot.clashes[0].from, spot.clashes[0].to], [5000, 5150]);
});

test('a history counts only if there is no gap between it and the tab', () => {
  const live = log(...holds('sam', 'a.ts', 1, 5000));
  const history = foldHistory(holds('sam', 'a.ts', 2, 1000), { from: 900, to: 4000 }, 4000);
  assert.deepEqual(hotspotSource(live, 4000, [history, null]), { logs: [history.log, live], since: 1000 });
  // The connection dropped after the relay answered.
  assert.deepEqual(hotspotSource(live, 4500, [history]), { logs: [live], since: 4500 });
  assert.deepEqual(hotspotSource(live, 4000, []), { logs: [live], since: 4000 });
});

test('of two histories the one that reaches further back is used', () => {
  const live = createSessionLog();
  const short = foldHistory([activity('ada', 3000, ['a.ts'])], { from: 3000, to: 4000 });
  const long = foldHistory([activity('ada', 1000, ['a.ts'])], { from: 1000, to: 4000 });
  assert.equal(hotspotSource(live, 4000, [short, long]).since, 1000);
  // An empty one proves nothing about how far back it goes.
  assert.equal(hotspotSource(live, 4000, [foldHistory([], { from: 0, to: 4000 })]).since, 4000);
});

test('a full log vouches only for what it still holds', () => {
  const full = log(...holds('sam', 'a.ts', MAX_TIMELINE + 5, 1000));
  assert.equal(hotspotSource(full, 500, []).since, 1000 + 5 * 600);
});
