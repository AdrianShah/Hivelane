/**
 * The dashboard's e2e crypto against the vectors hivelane/tests/test_crypto.py
 * checks the daemon with: the same passphrase must give the same keys, blobs
 * and hashes in WebCrypto as in Python, or a team's dashboard reads nothing.
 *
 * Run: npm run test:e2e-crypto (node --test with WebCrypto from
 * globalThis.crypto.subtle; Node strips the types).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  E2EDecoder,
  LOCKED_TEXT,
  UNREADABLE_TEXT,
  decryptBlob,
  deriveRoomKey,
  encryptBlob,
  fromHex,
  hashName,
  hashNames,
  BLOB_PREFIX,
  SALT_PREFIX,
  normalizeRoom,
  openEnvelope,
  padPlaintext,
  parseKeyFragment,
  repoToken,
  sealEnvelope,
  stripKeyFragment,
  toHex,
  type E2EState,
} from '../src/e2e.ts';

interface Vector {
  passphrase: string;
  room: string;
  canonical_room: string;
  salt: string;
  pbkdf2_iterations: number;
  stretched_hex: string;
  enc_key_hex: string;
  mac_key_hex: string;
  encryptions: { type: string; plaintext: string; padded_length: number; nonce_hex: string; blob: string }[];
  hashes: { value: string; token: string }[];
  repo_tokens: { repo_id: string; token: string }[];
}

const VECTORS = JSON.parse(
  readFileSync(new URL('../../protocol/e2e-test-vectors.json', import.meta.url), 'utf8'),
) as {
  vectors: Vector[];
  wrong_key: { passphrase: string; room: string; blob_from_vector: number; encryption: number };
};

test('keys, padded blobs, hashes and repo tokens match the shared vectors', async () => {
  assert.ok(VECTORS.vectors.length > 0);
  for (const vector of VECTORS.vectors) {
    assert.equal(normalizeRoom(vector.room), vector.canonical_room);
    const key = await deriveRoomKey(vector.passphrase, vector.room);
    assert.equal(key.version, 3);
    assert.equal(vector.salt, SALT_PREFIX + vector.canonical_room);
    assert.equal(toHex(key.stretchedRaw), vector.stretched_hex);
    assert.equal(toHex(key.encRaw), vector.enc_key_hex);
    assert.equal(toHex(key.macRaw), vector.mac_key_hex);
    for (const c of vector.encryptions) {
      const padded = padPlaintext(c.plaintext);
      assert.equal(new TextEncoder().encode(padded).length, c.padded_length);
      assert.equal(await encryptBlob(key, c.type, padded, fromHex(c.nonce_hex)), c.blob);
      assert.equal(await decryptBlob(key, c.type, c.blob), padded);
      const opened = await openEnvelope(key, c.blob);
      assert.equal(opened.type, c.type);
      assert.deepEqual(opened.envelope, JSON.parse(c.plaintext));
    }
    for (const h of vector.hashes) assert.equal(await hashName(key, h.value), h.token);
    for (const r of vector.repo_tokens) assert.equal(await repoToken(key, r.repo_id), r.token);
  }
});

test('a wrong passphrase does not open a blob', async () => {
  const w = VECTORS.wrong_key;
  const blob = VECTORS.vectors[w.blob_from_vector].encryptions[w.encryption];
  const key = await deriveRoomKey(w.passphrase, w.room);
  await assert.rejects(decryptBlob(key, blob.type, blob.blob), /decrypt/);
});

test('blobs from older key versions are refused with a clear reason', async () => {
  const vector = VECTORS.vectors[0];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const c = vector.encryptions[0];
  const body = c.blob.slice(BLOB_PREFIX.length);
  for (const older of [body, '2.' + body]) {
    await assert.rejects(decryptBlob(key, c.type, older), /older room key version/);
  }
  assert.deepEqual(await hashNames(key, vector.hashes[0].value), [vector.hashes[0].token]);
});
test('sealEnvelope pads to a bucket and round-trips', async () => {
  const key = await deriveRoomKey('correct horse battery staple', 'K7Q2XM');
  const blob = await sealEnvelope(key, 'intent', { v: 1, prompt: 'x'.repeat(300) });
  assert.ok(blob.startsWith('3.'));
  const opened = await openEnvelope(key, blob);
  assert.equal((opened.envelope as { prompt: string }).prompt.length, 300);
  assert.equal(padPlaintext('a'.repeat(257)).length, 512);
  assert.equal(padPlaintext('a'.repeat(20000)).length, 32768);
});

test('room codes normalise like the relay; the type is authenticated', async () => {
  assert.equal(normalizeRoom(' k7q2-xm9p '), 'K7Q2XM9P');
  assert.equal(normalizeRoom('k7 q2 xm'), 'K7Q2XM');
  const a = await deriveRoomKey('pw', 'k7q2xm');
  const b = await deriveRoomKey('pw', ' K7Q2-XM ');
  assert.equal(toHex(a.encRaw), toHex(b.encRaw));
  const blob = await encryptBlob(a, 'activity', '{"v":1}');
  await assert.rejects(decryptBlob(a, 'intent', blob), /decrypt/);
  assert.notEqual(await encryptBlob(a, 'activity', '{"v":1}'), blob); // random nonce
});

function activityFrame(vector: Vector, pathToken: string) {
  return {
    type: 'activity_update',
    user_id: 'sam',
    timestamp: 1,
    prompt: null,
    changes: [{ file_path: pathToken, diff: '', symbols: [] }],
    agent: 'cursor',
    branch: '',
    e2e: vector.encryptions[0].blob,
  };
}

test('the right key overlays real paths, diffs and prompts', async () => {
  const vector = VECTORS.vectors[0];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const states: E2EState[] = [];
  const decoder = new E2EDecoder(vector.passphrase, vector.room, (s) => states.push(s));
  const frame = activityFrame(vector, await hashName(key, 'server/room.py'));
  const out = await decoder.decode(frame);
  assert.equal(out.changes[0].file_path, 'server/room.py');
  assert.equal(out.changes[0].diff, '-a\n+b');
  assert.deepEqual(out.changes[0].symbols, ['Room.join']);
  assert.equal(out.prompt, 'fix the login bug');
  assert.equal(out.branch, 'main');
  assert.deepEqual(states, ['ok']);
  // Names learned from one blob read relay text elsewhere.
  const alert = await decoder.decode({
    type: 'conflict_alert',
    users: ['sam', 'ada'],
    file_path: await hashName(key, 'server/room.py'),
    verdict: 'overlapping',
    explanation: `both edited ${await hashName(key, 'server/room.py')}`,
    timestamp: 1,
  });
  assert.equal(alert.file_path, 'server/room.py');
  assert.equal(alert.explanation, 'both edited server/room.py');
});

test('a pending_update shows real paths, symbols, branch and base', async () => {
  const passphrase = 'correct horse battery staple';
  const room = 'K7Q2XM';
  const key = await deriveRoomKey(passphrase, room);
  const decoder = new E2EDecoder(passphrase, room, () => {});
  const out = await decoder.decode({
    type: 'pending_update',
    user_id: 'adrian',
    branch: await hashName(key, 'feat/nav'),
    base: await hashName(key, 'origin/main'),
    files: [{ path: await hashName(key, 'web/Header.tsx'), symbols: [await hashName(key, 'renderNav')], since: 5 }],
    timestamp: 10,
    e2e: await sealEnvelope(key, 'pending', {
      v: 1,
      files: [{ path: 'web/Header.tsx', symbols: ['renderNav'] }],
      branch: 'feat/nav',
      base: 'origin/main',
    }),
  });
  assert.deepEqual(out.files, [{ path: 'web/Header.tsx', symbols: ['renderNav'], since: 5 }]);
  assert.equal(out.branch, 'feat/nav');
  assert.equal(out.base, 'origin/main');
});

test("a wrong key shows can't decrypt, never garbage", async () => {
  const vector = VECTORS.vectors[0];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const states: E2EState[] = [];
  const decoder = new E2EDecoder(VECTORS.wrong_key.passphrase, vector.room, (s) => states.push(s));
  const token = await hashName(key, 'server/room.py');
  const out = await decoder.decode(activityFrame(vector, token));
  assert.equal(out.prompt, UNREADABLE_TEXT);
  assert.equal(out.changes[0].file_path, `can't decrypt·${token.slice(2, 8)}`);
  assert.equal(out.changes[0].diff, '');
  assert.deepEqual(states, ['bad-key']);
});

test('no key: locked placeholders and a locked state', async () => {
  const vector = VECTORS.vectors[0];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const states: E2EState[] = [];
  const decoder = new E2EDecoder(null, vector.room, (s) => states.push(s));
  const token = await hashName(key, 'server/room.py');
  const out = await decoder.decode(activityFrame(vector, token));
  assert.equal(out.prompt, LOCKED_TEXT);
  assert.equal(out.changes[0].file_path, `🔒 ${token.slice(2, 8)}`);
  assert.deepEqual(states, ['locked']);
  // Cleartext rooms pass through untouched.
  const plain = { type: 'intent_update', user_id: 'x', prompt: 'hello', timestamp: 1 };
  assert.equal(await decoder.decode(plain), plain);
});

test('the key travels in the fragment and is stripped from it', () => {
  assert.equal(parseKeyFragment('#k=abc-123_x'), 'abc-123_x');
  assert.equal(parseKeyFragment('#key=abc-123_x'), 'abc-123_x');
  assert.equal(parseKeyFragment('#view=1&k=a%2Bb'), 'a+b');
  assert.equal(parseKeyFragment('#view=1&key=a%2Bb'), 'a+b');
  assert.equal(parseKeyFragment('#bare-secret'), 'bare-secret');
  assert.equal(parseKeyFragment('#view=1'), null);
  assert.equal(parseKeyFragment(''), null);
  assert.equal(stripKeyFragment('#k=abc'), '');
  assert.equal(stripKeyFragment('#key=abc'), '');
  assert.equal(stripKeyFragment('#bare-secret'), '');
  assert.equal(stripKeyFragment('#view=1&k=abc'), '#view=1');
  assert.equal(stripKeyFragment('#view=1&key=abc'), '#view=1');
});

test('the decoder reads an activity frame end to end', async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const decoder = new E2EDecoder(vector.passphrase, 'k7q2 xm9p');
  const out = await decoder.decode(activityFrame(vector, await hashName(key, 'server/room.py')));
  assert.equal(out.changes[0].file_path, 'server/room.py');
  assert.equal(out.prompt, 'fix the login bug');
  assert.equal(out.branch, 'main');
});

test('the decoder opens a task and its notes, and locks them without a key', async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const hashed = await hashName(key, 'server/api.py');
  const frame = {
    type: 'task_update',
    task: {
      task_id: 'T1',
      title: '',
      files: [hashed],
      depends_on: [],
      status: 'done',
      created_by: 'sam',
      created_at: 1,
      updated_at: 2,
      e2e: await sealEnvelope(key, 'task', { v: 1, title: 'Add rate limiting', body: 'per user', text: '', files: ['server/api.py'] }),
      notes: [
        {
          user_id: 'ada',
          text: '',
          timestamp: 2,
          kind: 'done',
          e2e: await sealEnvelope(key, 'task', { v: 1, title: '', body: '', text: 'PR #12', files: [] }),
        },
      ],
    },
  };
  const out = await new E2EDecoder(vector.passphrase, vector.room).decode(frame);
  assert.equal(out.task.title, 'Add rate limiting');
  assert.equal(out.task.body, 'per user');
  assert.deepEqual(out.task.files, ['server/api.py']);
  assert.equal(out.task.notes[0].text, 'PR #12');

  const locked = await new E2EDecoder(null, vector.room).decode(frame);
  assert.equal(locked.task.title, LOCKED_TEXT);
  assert.equal(locked.task.notes[0].text, LOCKED_TEXT);
  assert.notEqual(locked.task.files[0], 'server/api.py');
});

test('the decoder opens the brief, and keeps it marked as locked without a key', async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const text = {
    title: 'Trip planner',
    goal: 'Plan a trip together',
    stack: 'FastAPI, React',
    constraints: 'No paid APIs',
    out_of_scope: 'Payments',
    contracts: 'GET /trips -> [Trip]',
  };
  const blank = { title: '', goal: '', stack: '', constraints: '', out_of_scope: '', contracts: '' };
  const frame = (e2e: string) => ({
    type: 'brief_update',
    brief: { ...blank, rev: 2, state: 'live', author: 'sam', updated_at: 5, e2e },
  });
  const sealed = frame(await sealEnvelope(key, 'brief', { v: 1, ...text }));
  const out = await new E2EDecoder(vector.passphrase, vector.room).decode(sealed);
  assert.deepEqual(out.brief, { ...sealed.brief, ...text, e2e: '' });

  const locked = await new E2EDecoder(null, vector.room).decode(sealed);
  assert.equal(locked.brief.title, LOCKED_TEXT);
  assert.equal(locked.brief.goal, '');
  assert.equal(locked.brief.e2e, sealed.brief.e2e);

  // A blob sealed as something else is not a plan, even with the right key.
  const swapped = frame(await sealEnvelope(key, 'task', { v: 1, ...text }));
  const refused = await new E2EDecoder(vector.passphrase, vector.room).decode(swapped);
  assert.equal(refused.brief.title, UNREADABLE_TEXT);
  assert.equal(refused.brief.goal, '');

  // No brief, and a readable one, pass through.
  const cleared = { type: 'brief_update', brief: null };
  assert.deepEqual(await new E2EDecoder(null, vector.room).decode(cleared), cleared);
  const plain = { type: 'brief_update', brief: { ...sealed.brief, ...text, e2e: '' } };
  assert.deepEqual(await new E2EDecoder(null, vector.room).decode(plain), plain);
});

test("a task's areas, check, branch and commit come out of the blobs, or stay locked", async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const commit = '0123456789abcdef0123456789abcdef01234567';
  const envelope = { v: 1, title: '', body: '', text: '', files: [], areas: [], check: '', branch: '', commit: '' };
  const frame = {
    type: 'task_update',
    task: {
      task_id: 'T1',
      title: '',
      check: '',
      files: [],
      areas: [await hashName(key, 'api')],
      depends_on: [],
      status: 'done',
      landing: 'pr',
      branch: await hashName(key, 'feat/limits'),
      commit: await hashName(key, commit),
      pr: 12,
      created_by: 'sam',
      created_at: 1,
      updated_at: 2,
      e2e: await sealEnvelope(key, 'task', { ...envelope, title: 'Limits', areas: ['api'], check: 'npm test' }),
      notes: [
        {
          user_id: 'ada',
          text: '',
          timestamp: 2,
          kind: 'done',
          e2e: await sealEnvelope(key, 'task', { ...envelope, text: 'done', branch: 'feat/limits', commit }),
        },
      ],
    },
  };
  const { task } = await new E2EDecoder(vector.passphrase, vector.room).decode(frame);
  assert.deepEqual(task.areas, ['api']);
  assert.equal(task.check, 'npm test');
  assert.equal(task.branch, 'feat/limits');
  assert.equal(task.commit, commit);
  assert.equal(task.pr, 12);

  for (const passphrase of [null, 'not the passphrase']) {
    const locked = (await new E2EDecoder(passphrase, vector.room).decode(frame)).task;
    for (const shown of [...locked.areas, locked.branch, locked.commit]) {
      assert.match(shown, passphrase ? /^can't decrypt·[0-9a-f]{6}$/ : /^🔒 [0-9a-f]{6}$/u);
    }
    assert.equal(locked.check, '');
  }
});

test('a task from a daemon or relay without the new fields gains none', async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const e2e = await sealEnvelope(key, 'task', { v: 1, title: 'Old', body: '', text: '', files: [] });
  const task: Record<string, unknown> = { task_id: 'T1', title: '', files: [], notes: [], e2e };
  const out = await new E2EDecoder(vector.passphrase, vector.room).decode({ type: 'task_update', task });
  assert.deepEqual(Object.keys(out.task).sort(), ['body', 'e2e', 'files', 'notes', 'task_id', 'title']);
});

test('a task the dashboard adds has its areas hashed and carries no check', async () => {
  const vector = VECTORS.vectors[1];
  const key = await deriveRoomKey(vector.passphrase, vector.room);
  const sealed = await new E2EDecoder(vector.passphrase, vector.room).sealTask({
    title: 'Limits',
    body: '',
    files: ['web/a.ts'],
    areas: ['api'],
  });
  assert.deepEqual(sealed.areas, [await hashName(key, 'api')]);
  assert.deepEqual(sealed.files, [await hashName(key, 'web/a.ts')]);
  assert.deepEqual(Object.keys(sealed).sort(), ['areas', 'e2e', 'files']);
  const { envelope } = await openEnvelope(key, sealed.e2e, ['task']);
  assert.deepEqual(envelope.areas, ['api']);
  assert.equal(envelope.check, '');
});
