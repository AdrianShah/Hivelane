import { useCallback, useEffect, useReducer, useRef, useState, type RefObject } from 'react';
import {
  ANSWER_TIMEOUT_MS,
  historyWaitMs,
  isLatestRequest,
  onHistoryChunk,
  sendHistoryRequest,
} from '../replay';
import { serverNowSeconds } from '../serverClock';
import type { FeedEvent } from '../types';
import { loadLastSeen, saveLastSeen } from './lastSeen';
import {
  HISTORY_LEAD_SECONDS,
  foldHistory,
  reduceAway,
  restoreAway,
  type AwayAction,
  type AwayState,
  type AwayWindow,
  type RecapHistory,
} from './recap';

/** How stale "last seen" can be after a crash, and how sleep is noticed. */
const SEEN_INTERVAL_MS = 15_000;

interface Options {
  roomId: string;
  connected: boolean;
  /** The room's history_hours; null until the relay's room_settings arrived. */
  historyHours: number | null;
  /** App's spectator socket; the history request goes out on it. */
  socketRef: RefObject<WebSocket | null>;
}

interface AwayRecap {
  away: AwayWindow | null;
  awayHistory: RecapHistory | null;
  dismissRecap: () => void;
}

/**
 * Tracks when this browser was not showing the room: the tab in the background
 * or closed. Hidden, not merely unfocused: a dashboard on a second monitor is
 * still being watched. When the tab missed some of that time, asks the relay
 * for its history.
 *
 * Lives in App rather than in the card, which is unmounted on other views.
 */
export function useAwayRecap({ roomId, connected, historyHours, socketRef }: Options): AwayRecap {
  const [openedAt] = useState(serverNowSeconds);
  const [state, dispatch] = useReducer(reduceAway, null, () =>
    restoreAway(loadLastSeen(roomId), openedAt, document.visibilityState !== 'hidden'),
  );
  const [history, setHistory] = useState<RecapHistory | null>(null);
  const away = state.window;

  // Offline, the screen shows old news: that is not seeing the room.
  const remember = useCallback(
    ({ seenAt, window: unread }: AwayState, online: boolean) => {
      if (online && seenAt != null) saveLastSeen(roomId, { at: seenAt, unread });
    },
    [roomId],
  );

  // Read by the listeners below, which stay subscribed across renders.
  const latest = useRef({ connected, state });
  useEffect(() => {
    // Only a lost connection is a drop, not the first connect still in progress.
    if (latest.current.connected && !connected) dispatch({ type: 'drop', at: serverNowSeconds() });
    latest.current = { connected, state };
    // Not from the background: another tab may have seen the room since.
    if (state.hiddenAt == null) remember(state, connected);
  }, [connected, state, remember]);

  useEffect(() => {
    const act = (action: AwayAction) => {
      // Saved here as well: a closing page may not live to render again.
      const { connected: online, state: current } = latest.current;
      if (action.type === 'hide') remember(reduceAway(current, action), online);
      dispatch(action);
    };
    const onChange = () => {
      const at = serverNowSeconds();
      act(
        document.visibilityState === 'hidden'
          ? { type: 'hide', at, connected: latest.current.connected }
          : { type: 'show', at },
      );
    };
    document.addEventListener('visibilitychange', onChange);
    const timer = window.setInterval(() => act({ type: 'tick', at: serverNowSeconds() }), SEEN_INTERVAL_MS);
    return () => {
      document.removeEventListener('visibilitychange', onChange);
      window.clearInterval(timer);
    };
  }, [remember]);

  // Ask for what this tab missed, and again after a reconnect: the drop may
  // have cut the answer short, and a new room key decodes it afresh.
  useEffect(() => {
    if (!away?.partial || !connected || historyHours == null) return;
    if (historyHours <= 0) {
      dispatch({ type: 'no-history', openedAt });
      return;
    }
    let request: number | null = null;
    let timer: number | undefined;
    const events: FeedEvent[] = [];
    const awaitAnswer = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        request = null;
        dispatch({ type: 'no-history', openedAt });
      }, ANSWER_TIMEOUT_MS);
    };
    const ask = () => {
      const ws = socketRef.current;
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      const wait = historyWaitMs();
      if (wait > 0) {
        timer = window.setTimeout(ask, wait + 50);
        return;
      }
      request = sendHistoryRequest(ws, Math.max(0, away.from - HISTORY_LEAD_SECONDS));
      awaitAnswer();
    };
    const unsubscribe = onHistoryChunk((chunk) => {
      if (request == null || !isLatestRequest(request)) return;
      events.push(...chunk.events);
      if (!chunk.done) {
        awaitAnswer();
        return;
      }
      window.clearTimeout(timer);
      request = null;
      setHistory(foldHistory(events, away));
    });
    ask();
    return () => {
      window.clearTimeout(timer);
      unsubscribe();
    };
  }, [away, connected, historyHours, openedAt, socketRef]);

  const dismissRecap = useCallback(() => dispatch({ type: 'dismiss' }), []);
  return { away, awayHistory: history, dismissRecap };
}
