/**
 * How close others' edits came to your own: the same function, elsewhere in a
 * file you worked on, or not near at all. Pure. What it finds is ranked in
 * recap.ts and worded in recapText.ts; hotspots.ts compares symbols the same way.
 */
import type { AwayWindow } from './away.ts';
import { isMine } from './identity.ts';
import { normPath } from './paths.ts';
import type { RecapContext } from './recapTypes.ts';
import type { SessionLog, Touch } from './sessionLog.ts';

/** `Room` and `Room.join` are the same place: a class and a method in it. */
export function sameSymbol(a: string, b: string): boolean {
  return a === b || a.startsWith(`${b}.`) || b.startsWith(`${a}.`);
}

/**
 * Whether an edit says where in the file it was. Not known without names
 * (an unsupported language), nor for "<module>", which is any code outside a
 * definition.
 */
export function isVague(symbols: string[]): boolean {
  return symbols.length === 0 || symbols.includes('<module>');
}

/** "<imports>" is a known place, but changing imports too is no news. */
export function namedSymbols(symbols: string[]): string[] {
  return symbols.filter((name) => !name.startsWith('<'));
}

/** Where you worked in one file, each with the first time you did. */
export interface YourFile {
  first: number;
  symbols: Map<string, number>;
  vague: number;
  unpushed: boolean;
}

export function yourFiles(log: SessionLog, me: string, unpushed: RecapContext['unpushed']): Map<string, YourFile> {
  const files = new Map<string, YourFile>();
  const add = (path: string, at: number, symbols: string[], pending: boolean) => {
    const file = files.get(path) ?? { first: at, symbols: new Map(), vague: Infinity, unpushed: false };
    file.first = Math.min(file.first, at);
    file.unpushed ||= pending;
    if (isVague(symbols)) file.vague = Math.min(file.vague, at);
    for (const name of namedSymbols(symbols)) file.symbols.set(name, Math.min(file.symbols.get(name) ?? at, at));
    files.set(path, file);
  };
  // Unpushed work counts whenever it was done.
  for (const file of unpushed) add(normPath(file.path), -Infinity, file.symbols ?? [], true);
  for (const touch of log.touches) {
    if (isMine(touch.user_id, me)) add(touch.file_path, touch.timestamp, touch.symbols, false);
  }
  return files;
}

/** How close someone's change came to your work in the file. */
type Closeness = 'same' | 'file' | 'elsewhere';
const CLOSENESS: Closeness[] = ['same', 'file', 'elsewhere'];

function closeness(touch: Touch, yours: YourFile): { how: Closeness; symbols: string[] } {
  const symbols = namedSymbols(touch.symbols).filter((theirs) =>
    [...yours.symbols].some(([mine, at]) => at < touch.timestamp && sameSymbol(mine, theirs)),
  );
  if (symbols.length > 0) return { how: 'same', symbols };
  return { how: isVague(touch.symbols) || yours.vague < touch.timestamp ? 'file' : 'elsewhere', symbols };
}

export interface Change {
  user: string;
  how: Closeness;
  unpushed: boolean;
  files: string[];
  symbols: string[];
  timestamp: number;
}

/** Others' changes in your files, one per person and closeness, latest first. */
export function changesNearYou(
  log: SessionLog,
  { from, to }: AwayWindow,
  me: string,
  yours: Map<string, YourFile>,
  told: Set<string>,
): Change[] {
  const perFile = new Map<string, Change>();
  for (let i = log.touches.length - 1; i >= 0 && log.touches[i].timestamp >= from; i -= 1) {
    const touch = log.touches[i];
    const { user_id: user, file_path: file, timestamp } = touch;
    const key = JSON.stringify([user, file]);
    const mine = yours.get(file);
    if (!mine || mine.first >= timestamp || timestamp > to || isMine(user, me) || told.has(key)) continue;
    const { how, symbols } = closeness(touch, mine);
    const prior = perFile.get(key);
    if (!prior) {
      perFile.set(key, { user, how, unpushed: mine.unpushed, files: [file], symbols, timestamp });
      continue;
    }
    // Several edits to the file: the closest one decides.
    if (CLOSENESS.indexOf(how) < CLOSENESS.indexOf(prior.how)) prior.how = how;
    prior.symbols = [...new Set([...prior.symbols, ...symbols])];
  }
  const changes = new Map<string, Change>();
  for (const c of perFile.values()) {
    const key = JSON.stringify([c.user, c.how, c.unpushed]);
    const prior = changes.get(key);
    if (!prior) changes.set(key, c);
    else {
      prior.files.push(...c.files);
      prior.symbols = [...new Set([...prior.symbols, ...c.symbols])];
    }
  }
  return [...changes.values()];
}
