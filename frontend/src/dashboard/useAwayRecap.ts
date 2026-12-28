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
  clipRange,
  foldHistory,
  rangeWindow,
  reduceAway,
  restoreAway,
  type AwayAction,
  type AwayState,
  type AwayWindow,
  type RecapHistory,
  type RecapRange,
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

/** What the recap card is about. */
export interface RecapView {
  /** There is an absence to recap, whether or not it is the one shown. */
  hasAway: boolean;
  /** The range picked by hand; null while the absence is shown. */
  range: RecapRange | null;
  /** The stretch of time shown; null when there is none. */
  window: AwayWindow | null;
  /** The relay's history for it, once asked for and answered. */
  history: RecapHistory | null;
}

interface AwayRecap {
  recap: RecapView;
  /** Show a stretch of time up to now, or null for the absence again. */
  pickRecap: (range: RecapRange | null) => void;
  dismissRecap: () => void;
}

interface PickedRange {
  range: RecapRange;
  window: AwayWindow;
  /** Start of the absence it was picked over: a new absence takes its place. */
  over: number | null;
}

/**
 * Tracks when this browser was not showing the room: the tab in the background
 * or closed. Hidden, not merely unfocused: a dashboard on a second monitor is
 * still being watched. Also holds a range picked by hand. When the tab missed
 * some of the time to recap, asks the relay for its history.
 *
 * Lives in App rather than in the card, which is unmounted on other views.
 */
export function useAwayRecap({ roomId, connected, historyHours, socketRef }: Options): AwayRecap {
  const [openedAt] = useState(serverNowSeconds);
  const [state, dispatch] = useReducer(reduceAway, null, () =>
    restoreAway(loadLastSeen(roomId), openedAt, document.visibilityState !== 'hidden'),
  );
  /** Newest first: the absence's and a picked range's, to switch between. */
  const [histories, setHistories] = useState<RecapHistory[]>([]);
  const [picked, setPicked] = useState<PickedRange | null>(null);
  const over = state.window?.from ?? null;
  const current = picked && picked.over === over ? picked : null;
  const shown = current?.window ?? state.window;

  /** Since when this tab has received everything. */
  const completeSince = useRef(openedAt);
  /** Stretches of time already answered on this connection. */
  const answered = useRef(new Set<string>());
  useEffect(() => {
    if (!connected) return;
    completeSince.current = serverNowSeconds();
    answered.current.clear();
  }, [connected]);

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
    if (!shown?.partial || !connected || historyHours == null) return;
    const key = `${shown.from}|${shown.to}`;
    if (answered.current.has(key)) return;
    const giveUp = () => {
      if (shown === state.window) dispatch({ type: 'no-history', openedAt });
      else setPicked((prev) => prev && { ...prev, window: clipRange(prev.window, completeSince.current) });
    };
    if (historyHours <= 0) {
      giveUp();
      return;
    }
    let request: number | null = null;
    let timer: number | undefined;
    const events: FeedEvent[] = [];
    const awaitAnswer = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        request = null;
        giveUp();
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
      request = sendHistoryRequest(ws, Math.max(0, shown.from - HISTORY_LEAD_SECONDS));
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
      answered.current.add(key);
      const folded = foldHistory(events, shown);
      setHistories((prev) => [folded, ...prev.filter((h) => h.from !== folded.from)].slice(0, 2));
    });
    ask();
    return () => {
      window.clearTimeout(timer);
      unsubscribe();
    };
  }, [shown, state.window, connected, historyHours, openedAt, socketRef]);

  const pickRecap = useCallback(
    (range: RecapRange | null) =>
      setPicked(range && { range, window: rangeWindow(range, serverNowSeconds(), completeSince.current), over }),
    [over],
  );
  const dismissRecap = useCallback(() => {
    setPicked(null);
    dispatch({ type: 'dismiss' });
  }, []);
  const recap: RecapView = {
    hasAway: state.window != null,
    range: current?.range ?? null,
    window: shown,
    history: histories.find((h) => h.from === shown?.from) ?? null,
  };
  return { recap, pickRecap, dismissRecap };
}
