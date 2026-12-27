import { useCallback, useEffect, useReducer, useRef } from 'react';
import { serverNowSeconds } from '../serverClock';
import { NOT_AWAY, reduceAway, type AwayState, type AwayWindow } from './recap';

/** A tab opened in the background is away from the start. */
function initialState(): AwayState {
  return document.visibilityState === 'hidden' ? { ...NOT_AWAY, hiddenAt: serverNowSeconds() } : NOT_AWAY;
}

/**
 * Tracks when this tab was in the background. Hidden, not merely unfocused:
 * a dashboard on a second monitor is still being watched.
 *
 * Lives in App rather than in the card, which is unmounted on other views.
 */
export function useAwayRecap(connected: boolean): { away: AwayWindow | null; dismiss: () => void } {
  const [state, dispatch] = useReducer(reduceAway, undefined, initialState);

  // Only a lost connection is a drop, not the first connect still in progress.
  const wasConnected = useRef(connected);
  useEffect(() => {
    if (wasConnected.current && !connected) dispatch({ type: 'drop', at: serverNowSeconds() });
    wasConnected.current = connected;
  }, [connected]);

  useEffect(() => {
    const onChange = () => {
      const at = serverNowSeconds();
      if (document.visibilityState === 'hidden') {
        dispatch({ type: 'hide', at, connected: wasConnected.current });
      } else {
        dispatch({ type: 'show', at });
      }
    };
    document.addEventListener('visibilitychange', onChange);
    return () => document.removeEventListener('visibilitychange', onChange);
  }, []);

  const dismiss = useCallback(() => dispatch({ type: 'dismiss' }), []);
  return { away: state.window, dismiss };
}
