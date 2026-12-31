import { serverNowSeconds } from '../serverClock.ts';

/** "Now" on both clocks a reducer may need, read once by whoever dispatches. */
export interface Clock {
  /** The relay's clock in seconds, best estimate (serverClock.ts). */
  relaySeconds: number;
  /** This browser's clock, ms epoch. */
  localMs: number;
}

export function readClock(): Clock {
  return { relaySeconds: serverNowSeconds(), localMs: Date.now() };
}
