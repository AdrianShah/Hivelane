/**
 * `state` with `part` applied, or `state` itself when `part` changes nothing:
 * React skips the render for a reducer that returns the same object, and most
 * frames (repeats, expiry checks every few seconds) change nothing.
 */
export function patch<S extends object>(state: S, part: Partial<S>): S {
  for (const key of Object.keys(part) as (keyof S)[]) {
    if (!Object.is(part[key], state[key])) return { ...state, ...part };
  }
  return state;
}
