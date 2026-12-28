/**
 * Links for the pull request and issue numbers on tasks.
 *
 * The dashboard is never told a repo's address: a repo_id is only a hash of
 * it (hivelane/gitinfo.py compute_repo_id). But people do paste the pull
 * request's address into a task's result, and hashing "github.com/owner/name"
 * tells whether an address names the task's own repo. So text a teammate
 * wrote is never used as a link; it is only a guess that has to match, and
 * the link is then built here from its owner and name. With no match (or in
 * an encrypted room, where repo ids are keyed) numbers stay plain text.
 */
import type { Task } from '../types.ts';

/** What compute_repo_id gives for a repo with an origin remote. */
const REPO_ID = /^[0-9a-f]{16}$/;
const ADDRESS = /https:\/\/github\.com\/([a-z0-9][a-z0-9-]{0,38})\/([a-z0-9._-]{1,100})\/(?:pull|issues)\/\d/gi;
/** Guesses tried per repo, so a room full of links costs a bounded number of hashes. */
export const MAX_GUESSES = 20;

/** "owner/name" of the repos whose GitHub addresses appear in tasks, by the repo_id they may belong to. */
export function repoGuesses(tasks: Record<string, Task>): [repoId: string, slug: string][] {
  const guesses = new Map<string, Set<string>>();
  for (const task of Object.values(tasks)) {
    const repoId = task.repo_id ?? '';
    if (!REPO_ID.test(repoId)) continue;
    for (const text of [task.title, task.body ?? '', ...task.notes.map((n) => n.text)]) {
      for (const [, owner, name] of text.matchAll(ADDRESS)) {
        if (name === '.' || name === '..') continue;
        const slugs = guesses.get(repoId) ?? new Set<string>();
        if (slugs.size < MAX_GUESSES) slugs.add(`${owner}/${name}`);
        guesses.set(repoId, slugs);
      }
    }
  }
  return [...guesses].flatMap(([repoId, slugs]) => [...slugs].map((slug): [string, string] => [repoId, slug]));
}

/** The guesses that are right: repo_id -> "owner/name". Empty where WebCrypto
 * is unavailable (plain-http pages). */
export async function matchRepos(guesses: readonly [string, string][]): Promise<Map<string, string>> {
  const found = new Map<string, string>();
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return found;
  for (const [repoId, slug] of guesses) {
    if (found.has(repoId)) continue;
    const digest = await subtle.digest('SHA-256', new TextEncoder().encode(`github.com/${slug}`));
    const hex = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
    if (hex.startsWith(repoId)) found.set(repoId, slug);
  }
  return found;
}

/** The address of a pull request or issue, or null when it cannot be known. */
export function githubUrl(slug: string | undefined, kind: 'pull' | 'issues', number: number | undefined): string | null {
  if (!slug || !Number.isSafeInteger(number) || (number ?? 0) <= 0) return null;
  const [owner, name] = slug.split('/');
  return `https://github.com/${encodeURIComponent(owner)}/${encodeURIComponent(name)}/${kind}/${number}`;
}
