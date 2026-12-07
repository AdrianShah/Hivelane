import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import test from 'node:test';

const store = new Map<string, string>();
(globalThis as unknown as { window: unknown }).window = {
  location: { search: '', origin: 'https://dash.example', protocol: 'https:', host: 'dash.example', port: '' },
  sessionStorage: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  },
};

const { joinCommand, normalizeRelayUrl, normalizeRoomCode, rememberRelay, setupCommand, shellQuote, upCommand } = await import(
  '../../src/relayUrl.ts'
);

/** The argv /bin/sh hands `hivelane` for a copied line (pipx/hivelane stubbed). */
function shellArgv(command: string): string[] {
  const script = `pipx() { :; }\nhivelane() { for a in "$@"; do printf '%s\\0' "$a"; done; }\n${command}\n`;
  const out = execFileSync('/bin/sh', ['-c', script], { encoding: 'utf8' });
  return out.split('\0').slice(0, -1);
}

const injected = [
  "wss://relay.example/x;echo$IFS'INJECTED';:/ws",
  "wss://relay.example/$(echo$IFS'INJECTED')/ws",
  'wss://relay.example/a|id/ws',
  'wss://relay.example/a&id&/ws',
  "wss://relay.example/it's/ws",
  'wss://re$(id)lay.example/ws',
];

test('normalizeRelayUrl rejects relay URLs carrying shell syntax', () => {
  for (const raw of injected) assert.equal(normalizeRelayUrl(raw), null, raw);
  assert.equal(normalizeRelayUrl('https://relay.example/base/'), 'wss://relay.example/base/ws');
  assert.equal(normalizeRelayUrl('ws://[::1]:8000/ws/K7M2PQ2X'), 'ws://[::1]:8000/ws');
});

test('a crafted ?relay= is not remembered for the tab', () => {
  for (const raw of injected) {
    assert.equal(rememberRelay(raw), null, raw);
    assert.equal(store.get('hivelane.relay'), undefined);
  }
});

test('copied setup and join lines pass every value as one literal argument', () => {
  assert.equal(rememberRelay('wss://relay.example/ws'), 'wss://relay.example/ws');
  assert.equal(upCommand('k7m2-pq2x'), 'hivelane up --room K7M2PQ2X --relay wss://relay.example/ws');
  assert.deepEqual(shellArgv(setupCommand('K7M2PQ2X')), ['up', '--room', 'K7M2PQ2X', '--relay', 'wss://relay.example/ws']);

  const room = "AB$(echo INJECTED)';echo INJECTED;'";
  assert.deepEqual(shellArgv(upCommand(room)).slice(0, 3), ['up', '--room', normalizeRoomCode(room)]);

  const link = "https://dash.example/j/K7M2PQ2X?relay=x#invite=a'$(echo INJECTED)`id`!x";
  assert.deepEqual(shellArgv(upCommand('K7M2PQ2X', link)), ['up', '--room', link]);
  assert.deepEqual(shellArgv(joinCommand(link, 'wss://relay.example/ws')), ['join', link]);
});

test('shellQuote round-trips arbitrary text through /bin/sh', () => {
  for (const value of ['', 'plain', "it's", "'", '$(id)', '`id`', 'a b;c|d&e', '"\\$x', '~/x', '!x']) {
    assert.deepEqual(shellArgv(`hivelane ${shellQuote(value)}`), [value], value);
  }
});

