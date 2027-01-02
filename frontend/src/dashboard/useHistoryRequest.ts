import { useEffect, useEffectEvent, useRef, type RefObject } from 'react';
import {
  ANSWER_TIMEOUT_MS,
  historyWaitMs,
  isLatestRequest,
  onHistoryChunk,
  sendHistoryRequest,
} from '../replay';
import type { FeedEvent } from '../types';
import { HISTORY_LEAD_SECONDS } from './recapHistory';

/** What a view needs to ask the relay for the room's history. */
export interface HistoryAccess {
  connected: boolean;
  /** The room's history_hours; null until the relay's room_settings arrived. */
  historyHours: number | null;
  /** App's spectator socket; the request goes out on it. */
  socketRef: RefObject<WebSocket | null>;
}

interface Handlers {
  onAnswer: (events: FeedEvent[]) => void;
  /** The room keeps no history, or the relay did not answer. */
  onNone: () => void;
}

/**
 * Asks for the room's history from some time before `wanted.from`, once per
 * stretch of time and connection: a drop may have cut the answer short, and a
 * new room key decodes it afresh. A new `wanted` object asks again unless that
 * stretch was answered. Several views may use it; they wait for their turn,
 * since the relay answers a socket only once in a while.
 */
export function useHistoryRequest(
  wanted: { from: number; to: number } | null,
  { connected, historyHours, socketRef }: HistoryAccess,
  handlers: Handlers,
): void {
  const onAnswer = useEffectEvent(handlers.onAnswer);
  const onNone = useEffectEvent(handlers.onNone);
  /** Stretches of time already answered on this connection. */
  const answered = useRef(new Set<string>());
  useEffect(() => {
    if (connected) answered.current.clear();
  }, [connected]);

  useEffect(() => {
    if (!wanted || !connected || historyHours == null) return;
    const key = `${wanted.from}|${wanted.to}`;
    if (answered.current.has(key)) return;
    if (historyHours <= 0) {
      onNone();
      return;
    }
    let request: number | null = null;
    let timer: number | undefined;
    const events: FeedEvent[] = [];
    const awaitAnswer = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        request = null;
        onNone();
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
      request = sendHistoryRequest(ws, Math.max(0, wanted.from - HISTORY_LEAD_SECONDS));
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
      onAnswer(events);
    });
    ask();
    return () => {
      window.clearTimeout(timer);
      unsubscribe();
    };
  }, [wanted, connected, historyHours, socketRef]);
}
