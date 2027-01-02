/**
 * Downloading a page's code when its route opens (src/pageLoad.ts): a tab
 * from before a deploy reloads once, and never in a loop. Run: npm run test:unit.
 */
import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { importPage, type Tab } from '../../src/pageLoad.ts';

const gone = () => Promise.reject(new TypeError('Failed to fetch dynamically imported module'));
const page = { default: 'the page' };

/** A tab whose sessionStorage outlives its reloads, as a browser's does. */
function fakeTab(t: TestContext, { online = true, blocked = false } = {}) {
  t.mock.method(console, 'warn', () => {});
  const stored = new Map<string, string>();
  const state = { reloads: 0, online };
  const tab: Tab = {
    storage: () => {
      if (blocked) throw new DOMException('denied', 'SecurityError');
      return {
        getItem: (key) => stored.get(key) ?? null,
        setItem: (key, value) => void stored.set(key, value),
        removeItem: (key) => void stored.delete(key),
      };
    },
    online: () => state.online,
    reload: () => {
      state.reloads += 1;
    },
  };
  return { tab, state, stored };
}

/** Settled value, or 'pending' while the page waits for the reload. */
function outcome<T>(promise: Promise<T>): Promise<T | 'pending'> {
  return Promise.race([promise, new Promise<'pending'>((resolve) => setImmediate(() => resolve('pending')))]);
}

test('a page that loads is handed on, and nothing is noted', async (t) => {
  const { tab, state, stored } = fakeTab(t);
  assert.equal(await importPage('room', async () => page, tab), page);
  assert.equal(state.reloads, 0);
  assert.equal(stored.size, 0);
});

test('an old tab after a deploy reloads once and stays as it is until then', async (t) => {
  const { tab, state } = fakeTab(t);
  assert.equal(await outcome(importPage('room', gone, tab)), 'pending');
  assert.equal(state.reloads, 1);
  // The reloaded tab asks for the new file name. The next deploy may reload again.
  assert.equal(await importPage('room', async () => page, tab), page);
  assert.equal(await outcome(importPage('room', gone, tab)), 'pending');
  assert.equal(state.reloads, 2);
});

test('still gone after the reload: says so instead of reloading for ever', async (t) => {
  const { tab, state } = fakeTab(t);
  await outcome(importPage('room', gone, tab));
  for (let i = 0; i < 3; i++) assert.equal(await importPage('room', gone, tab), null);
  assert.equal(state.reloads, 1);
});

test('one page that loads does not clear the note of another that does not', async (t) => {
  const { tab, state } = fakeTab(t);
  await outcome(importPage('room', gone, tab));
  await importPage('updates', async () => page, tab);
  assert.equal(await importPage('room', gone, tab), null);
  assert.equal(state.reloads, 1);
});

test('offline, or without storage to remember a reload, it never reloads', async (t) => {
  const offline = fakeTab(t, { online: false });
  assert.equal(await importPage('room', gone, offline.tab), null);
  assert.equal(offline.state.reloads, 0);
  offline.state.online = true;
  await outcome(importPage('room', gone, offline.tab));
  assert.equal(offline.state.reloads, 1, 'the failure offline did not use up the reload');

  const blocked = fakeTab(t, { blocked: true });
  assert.equal(await importPage('room', gone, blocked.tab), null);
  assert.equal(await importPage('room', async () => page, blocked.tab), page);
  assert.equal(blocked.state.reloads, 0);
});
