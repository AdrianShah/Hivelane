/**
 * The recap in words: one line per item, the summary, and the plain text to
 * copy into a chat. Pure. Nothing here decides what is said or in which order
 * (recap.ts does).
 */
import { baseName, names, plural } from './headline.ts';
import { isMine } from './identity.ts';
import type { Change } from './recapNearYou.ts';
import { landingText, taskText } from './recapTasks.ts';
import type { Recap, RecapCollision, RecapPerson, RecapPlan } from './recapTypes.ts';
import { oneLine } from './taskReducer.ts';

function someOf(items: string[], max = 2): string {
  const rest = items.length - max;
  return rest > 0 ? `${items.slice(0, max).join(', ')} and ${rest} more` : names(items);
}

/** "login.ts, session.ts and 2 more" */
export function fileList(files: string[], max = 2): string {
  return someOf(files.map(baseName), max);
}

export function changeText({ user, how, unpushed, files, symbols }: Change): string {
  const yours = unpushed ? 'where you have unpushed changes' : 'which you edited earlier';
  if (how === 'elsewhere') return `${user} changed other parts of ${fileList(files)}, ${yours}`;
  if (how === 'file') return `${user} changed ${fileList(files)}, ${yours}`;
  return `${user} changed ${someOf(symbols)}${files.length === 1 ? ` in ${fileList(files)}` : ''}, ${yours}`;
}

/** The recap's one-line summary. */
export function recapSummary(recap: Recap): string {
  const parts: string[] = [];
  const finished = recap.tasks.filter((t) => t.kind === 'finished').length;
  if (finished > 0) parts.push(`${plural(finished, 'task')} finished.`);
  if (recap.edits > 0) {
    parts.push(
      `${plural(recap.people.length, 'agent')} made ${plural(recap.edits, 'edit')} in ${plural(recap.files, 'file')}.`,
    );
  }
  const collisions = [
    recap.held > 0 ? plural(recap.held, 'held edit') : '',
    recap.overlaps > 0 ? plural(recap.overlaps, 'overlap') : '',
    recap.warned > 0 ? plural(recap.warned, 'warning') : '',
  ].filter(Boolean);
  if (collisions.length > 0) parts.push(`${names(collisions)}.`);
  else if (recap.edits > 0) parts.push('Nothing collided.');
  if (parts.length > 0) return parts.join(' ');
  return recap.tasks.length > 0 ? 'No edits, but the task list changed.' : `${plural(recap.plans.length, 'new plan')}.`;
}

function timesText(count: number): string {
  return count === 1 ? '' : count === 2 ? ' twice' : ` ${count} times`;
}

/** What to add for a collision that is not over. */
export function stillText(c: RecapCollision, me = ''): string {
  if (!c.active) return '';
  if (c.kind === 'conflict') return 'still overlapping';
  // "sam is waiting for your edit" says it already.
  return !me || isMine(c.users[0], me) ? 'still held' : '';
}

/** A collision that involves you, told from your side. */
export function yourCollisionText(c: RecapCollision, me: string): string {
  const files = fileList(c.files);
  const edit = `${c.files.length > 1 ? 'edits' : 'edit'} to ${files}`;
  const times = timesText(c.count);
  if (c.kind === 'conflict') {
    const others = c.users.filter((id) => !isMine(id, me));
    return others.length === 0
      ? `Your agents ${names(c.users)} overlapped${times} on ${files}`
      : `${names(['You', ...others])} overlapped${times} on ${files}`;
  }
  const [user] = c.users;
  if (isMine(user, me)) {
    return c.kind === 'block'
      ? `Your ${edit} ${c.files.length > 1 ? 'were' : 'was'} held${times}${c.others.length > 0 ? ` by ${names(c.others)}` : ''}`
      : `You were warned${times} about ${files}`;
  }
  if (c.kind === 'warn') return `${user} was warned${times} about ${files}, which you were working on`;
  return c.active ? `${user} is waiting for your ${edit}` : `${user} was held${times} by your ${edit}`;
}

export function collisionText(c: RecapCollision): string {
  const file = fileList(c.files);
  const times = timesText(c.count);
  if (c.kind === 'conflict') return `${names(c.users)} overlapped${times} on ${file}`;
  return c.kind === 'block'
    ? `${c.users[0]} was held${times} on ${file}`
    : `${c.users[0]} was warned${times} about ${file}`;
}

export function personText(p: RecapPerson, me = ''): string {
  const who = p.user_id === me ? 'You' : isMine(p.user_id, me) ? `You (${p.user_id})` : p.user_id;
  return `${who} made ${plural(p.edits, 'edit')} in ${fileList(p.files)}`;
}

export function planText(p: RecapPlan): string {
  if (p.files.length === 0) return `${p.user_id} has a new plan`;
  return `${p.user_id} plans to change ${fileList(p.files)}`;
}

/** Collisions listed in the copied text; the summary line counts them all. */
const MAX_COPIED_COLLISIONS = 5;
/** An agent's prompt can be pages long. */
const MAX_COPIED_NOTE = 120;

/**
 * The recap as plain text for a chat. Build it without `me`: whoever reads it
 * there is not "you". It leaves out the room code, which lets people in.
 */
export function recapText(recap: Recap, title: string): string {
  const note = (text: string | null) => (text?.trim() ? `: ${oneLine(text.replace(/\s+/g, ' '), MAX_COPIED_NOTE)}` : '');
  const section = (heading: string, lines: string[]) =>
    lines.length > 0 ? ['', heading, ...lines.map((line) => `- ${line}`)] : [];
  const rest = recap.collisions.length - MAX_COPIED_COLLISIONS;
  return [
    title,
    recapSummary(recap),
    ...section(
      'Tasks',
      recap.tasks.map((t) => {
        const landing = landingText(t);
        return `${taskText(t)}${landing ? ` (${landing})` : ''}`;
      }),
    ),
    ...section(
      'Who did what',
      recap.people.map((p) => `${personText(p)}${note(p.intent)}`),
    ),
    ...section('Collisions', [
      ...recap.collisions
        .slice(0, MAX_COPIED_COLLISIONS)
        .map((c) => `${collisionText(c)}${c.active ? ` (${stillText(c)})` : ''}`),
      ...(rest > 0 ? [`${rest} more`] : []),
    ]),
    ...section(
      'Coming up',
      recap.plans.map((p) => `${planText(p)}${note(p.summary)}`),
    ),
    ...(recap.partial ? ['', 'This may be incomplete.'] : []),
  ].join('\n');
}
