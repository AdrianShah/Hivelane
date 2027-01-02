/**
 * How long the dashboard waits before it opens the relay's socket again.
 * Plain TypeScript (no JSX) so node --test can check it.
 *
 * The relay rate-limits connection attempts. A flat retry sits at that
 * budget forever and locks the dashboard out of its own room, so back off
 * and let the server's retry_after win when it sends one.
 */
export const RECONNECT_BASE_MS = 1_000;
export const RECONNECT_MAX_MS = 30_000;

export class Backoff {
  private attempt = 0;
  private retryAfterMs = 0;

  /** The relay admitted the socket: the next drop starts from the beginning. */
  reset(): void {
    this.attempt = 0;
  }

  /** The relay's rate_limited frame: the next wait is this long (seconds). */
  retryAfter(seconds: number | undefined): void {
    this.retryAfterMs = Math.max(0, (seconds ?? 0) * 1000);
  }

  /** The wait before the next attempt, ms. */
  next(): number {
    const attempt = this.attempt;
    this.attempt += 1;
    if (this.retryAfterMs > 0) {
      const wait = this.retryAfterMs;
      this.retryAfterMs = 0;
      return wait;
    }
    const capped = Math.min(RECONNECT_BASE_MS * 2 ** attempt, RECONNECT_MAX_MS);
    // Jitter keeps several dashboards from retrying in lockstep.
    return capped * (0.5 + Math.random() * 0.5);
  }
}
