/**
 * Pull request and issue links on tasks (src/dashboard/githubLinks.ts): only
 * for a repo whose address hashes to the task's repo_id, never a teammate's
 * link as it is. Run: npm run test:unit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { MAX_GUESSES, githubUrl, matchRepos, repoGuesses } from '../../src/dashboard/githubLinks.ts';
import type { Task } from '../../src/types.ts';

/** As hivelane/gitinfo.py compute_repo_id. */
const repoId = (slug: string) => createHash('sha256').update(`github.com/${slug}`).digest('hex').slice(0, 16);

function noted(id: string, repo_id: string, text: string): Task {
  return {
    task_id: id, repo_id, title: 'x', files: [], depends_on: [], status: 'done', created_by: 'sam',
    created_at: 1, updated_at: 1, notes: [{ user_id: 'ada', text, timestamp: 1, kind: 'done' }],
  };
}

const known = async (...tasks: Task[]) =>
  matchRepos(repoGuesses(Object.fromEntries(tasks.map((t) => [t.task_id, t]))));

test("a result naming the task's own repo gives that repo's address", async () => {
  const id = repoId('acme/web.app');
  const repos = await known(noted('T1', id, 'opened https://github.com/acme/web.app/pull/12, CI is green'));
  assert.deepEqual([...repos], [[id, 'acme/web.app']]);
  assert.equal(githubUrl(repos.get(id), 'pull', 12), 'https://github.com/acme/web.app/pull/12');
  assert.equal(githubUrl(repos.get(id), 'issues', 4), 'https://github.com/acme/web.app/issues/4');
});

test('any other address is never used', async () => {
  const id = repoId('acme/app');
  const repos = await known(
    noted('T1', id, 'https://github.com/evil/app/pull/12'),
    noted('T2', id, 'https://github.com.evil.example/acme/app/pull/12 http://github.com/acme/app/pull/1'),
    noted('T3', id, 'https://evil@github.com/acme/app/pull/12 javascript:alert(1)'),
    // An encrypted room's keyed repo token, and a task with no repo.
    noted('T4', 'h:0123456789abcdef0123456789abcdef', 'https://github.com/acme/app/pull/12'),
    noted('T5', '', 'https://github.com/acme/app/pull/12'),
  );
  assert.equal(repos.size, 0);
});

test('guesses per repo are bounded', () => {
  const id = repoId('acme/app');
  const text = Array.from({ length: 100 }, (_, i) => `https://github.com/acme/r${i}/pull/1`).join(' ');
  assert.equal(repoGuesses({ T1: noted('T1', id, text) }).length, MAX_GUESSES);
});

test('no number or no repo, no link', () => {
  assert.equal(githubUrl(undefined, 'pull', 12), null);
  for (const n of [0, -1, 1.5, NaN, undefined]) assert.equal(githubUrl('acme/app', 'pull', n), null);
});
