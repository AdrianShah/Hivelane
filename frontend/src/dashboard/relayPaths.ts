/**
 * How the relay names the files this dashboard shows: displayed path -> the
 * relay's (a hash in e2e rooms), and relay path -> repo_id. A go-first must
 * name the file exactly as the relay keys it.
 *
 * Plain TypeScript, unit-tested under node --test (tests/unit/relay-paths.test.ts).
 */
import type { FeedEvent } from '../types';

/** Paths remembered for e2e raw-path and repo lookups. */
const MAX_PATHS = 500;

function remember<K, V>(map: Map<K, V>, key: K, value: V): void {
  map.delete(key);
  map.set(key, value);
  if (map.size > MAX_PATHS) map.delete(map.keys().next().value as K);
}

export class RelayPaths {
  private readonly rawPaths = new Map<string, string>();
  private readonly repos = new Map<string, string>();

  /** Remember how the relay names a path (and its repo) before e2e decoding. */
  note(raw: FeedEvent, decoded: FeedEvent): void {
    const pairs: [string, string, string][] = [];
    const repo = (raw as { repo_id?: string }).repo_id ?? '';
    if ('file_path' in raw && 'file_path' in decoded) {
      pairs.push([String(decoded.file_path), String(raw.file_path), repo]);
    }
    if (raw.type === 'activity_update' && decoded.type === 'activity_update') {
      raw.changes.forEach((change, i) => {
        const shown = decoded.changes[i]?.file_path;
        if (shown) pairs.push([shown, change.file_path, repo]);
      });
    }
    for (const [shown, relay, repoId] of pairs) {
      remember(this.rawPaths, shown, relay);
      if (repoId || !this.repos.has(relay)) remember(this.repos, relay, repoId);
    }
  }

  /** The relay's name for a displayed path; itself when never heard of. */
  relayPath(shown: string): string {
    return this.rawPaths.get(shown) ?? shown;
  }

  /** The repo a relay path belongs to; "" when unknown. */
  repoOf(relayPath: string): string {
    return this.repos.get(relayPath) ?? '';
  }

  /** The repo of every path heard of ("" where the relay named none). */
  repoIds(): string[] {
    return [...this.repos.values()];
  }

  clear(): void {
    this.rawPaths.clear();
    this.repos.clear();
  }
}
