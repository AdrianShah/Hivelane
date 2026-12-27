/**
 * Which names in a room are one person (src/dashboard/identity.ts).
 * Run: npm run test:unit
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { isMine, mainNames } from '../../src/dashboard/identity.ts';
import { DEFAULT_PREFS, loadPrefs, savePrefs, subscribePrefs } from '../../src/notifications.ts';

test('your lanes are yours, a name that only starts alike is not', () => {
  assert.ok(isMine('ada', 'ada'));
  assert.ok(isMine('ada-codex', 'ada'));
  assert.ok(isMine('ada-lee-codex', 'ada-lee'));
  assert.equal(isMine('adam', 'ada'), false);
  assert.equal(isMine('ada', 'ada-codex'), false);
  assert.equal(isMine('ada', ''), false);
  assert.equal(isMine('', ''), false);
});

test('a long name is recognised where the relay limit cut it', () => {
  // lane_name("christopherjohn", "claude"): 20 characters at most.
  assert.ok(isMine('christopherjo-claude', 'christopherjohn'));
  assert.equal(isMine('christopherj-claude', 'christopherjohn'), false);
  // The cut leaves no dash of its own behind.
  assert.ok(isMine('christopher-codex123', 'christopher-j-smith'));
  assert.equal(isMine('chris-claude', 'christopherjohn'), false);
});

test('people are listed without their lanes', () => {
  assert.deepEqual(mainNames(['sam', 'ada-codex', 'ada', 'lin-claude']), ['ada', 'lin-claude', 'sam']);
});

test('whoever listens hears a changed name, until they stop', () => {
  let heard = 0;
  const stop = subscribePrefs(() => (heard += 1));
  savePrefs('IDENTITY', { ...DEFAULT_PREFS, myName: 'ada' });
  assert.equal(loadPrefs('identity').myName, 'ada');
  stop();
  savePrefs('IDENTITY', DEFAULT_PREFS);
  assert.equal(heard, 1);
});
