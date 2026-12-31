/**
 * Tells the relay's stored catch-up from live traffic on one socket, and works
 * out who left while the socket was down: the catch-up re-announces every
 * current member (user_joined) right after room_settings and
 * room_policy_update. A lane still shown online but not re-announced left in
 * the meantime, and no user_left will ever come for it.
 *
 * Plain TypeScript, unit-tested under node --test (tests/unit/relay-connection.test.ts).
 */
import type { FeedEvent } from '../types';

/** With no non-roster frame after it, the catch-up roster ends this long after room_settings. */
export const ROSTER_SETTLE_MS = 2_000;

export class CatchUp {
  private phase: 'waiting' | 'collecting' | 'done' = 'waiting';
  private announced = new Set<string>();
  private timer: ReturnType<typeof setTimeout> | undefined;
  private readonly onRoster: (present: ReadonlySet<string>) => void;

  constructor(onRoster: (present: ReadonlySet<string>) => void) {
    this.onRoster = onRoster;
  }

  /** A new socket: the relay is about to replay the room. */
  restart(): void {
    this.stop();
    this.phase = 'waiting';
    this.announced = new Set<string>();
  }

  /** The socket is gone; a roster it did not finish says nothing. */
  stop(): void {
    if (this.timer) clearTimeout(this.timer);
  }

  /** Nothing of the catch-up was applied yet. */
  get waiting(): boolean {
    return this.phase === 'waiting';
  }

  /** The catch-up's roster is complete: what comes now is news. */
  get live(): boolean {
    return this.phase === 'done';
  }

  /** The room's settings open the catch-up. False when they came during or after it. */
  begin(): boolean {
    if (this.phase !== 'waiting') return false;
    this.phase = 'collecting';
    this.timer = setTimeout(() => this.finish(), ROSTER_SETTLE_MS);
    return true;
  }

  /** Every frame, in order: members are noted, the first other frame ends the roster. */
  note(item: FeedEvent): void {
    if (this.phase !== 'collecting') return;
    if (item.type === 'user_joined') this.announced.add(item.user_id);
    else if (item.type !== 'room_settings' && item.type !== 'room_policy_update') this.finish();
  }

  private finish(): void {
    if (this.phase !== 'collecting') return;
    this.phase = 'done';
    this.stop();
    this.onRoster(this.announced);
  }
}
