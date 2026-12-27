/**
 * Which of a room's names are one person. The first session of someone's
 * agent speaks under their own name; every other one gets a lane named after
 * them, "ada-codex" (hivelane/daemon.py lane_name).
 */

/** The relay's limit (server/sanitize.py): a long name is cut to fit a lane's suffix. */
const NAME_MAX_LENGTH = 20;

/** True when `id` is `me` or one of their lanes. An empty `me` is nobody. */
export function isMine(id: string, me: string): boolean {
  if (!me) return false;
  if (id === me || id.startsWith(`${me}-`)) return true;
  // "christopherjohn" + "claude" does not fit: the lane is "christopherjo-claude".
  for (let dash = id.indexOf('-'); dash > 0; dash = id.indexOf('-', dash + 1)) {
    const room = NAME_MAX_LENGTH - (id.length - dash);
    if (me.length > room && id.slice(0, dash) === me.slice(0, Math.max(1, room)).replace(/[-_]+$/, '')) return true;
  }
  return false;
}

/** Names that are not a lane of another name in the list, sorted. */
export function mainNames(ids: string[]): string[] {
  return ids.filter((id) => !ids.some((other) => other !== id && isMine(id, other))).sort();
}
