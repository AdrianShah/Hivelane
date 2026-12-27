import { useCallback, useSyncExternalStore } from 'react';
import { loadPrefs, relayName, savePrefs, subscribePrefs } from '../notifications';

/**
 * The name this browser's person uses in a room, "" until they say. Kept with
 * the room's notification preferences, which asked for it first, so there is
 * one answer to "who are you here".
 */
export function useMyName(roomId: string): [string, (name: string) => void] {
  const me = useSyncExternalStore(subscribePrefs, () => relayName(loadPrefs(roomId).myName));
  const setMe = useCallback(
    (name: string) => savePrefs(roomId, { ...loadPrefs(roomId), myName: relayName(name) }),
    [roomId],
  );
  return [me, setMe];
}
