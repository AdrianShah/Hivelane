import { useCallback, useMemo, useState } from 'react';
import { serverNowSeconds } from '../serverClock';
import { hotspotSource } from './hotspots';
import { rangeWindow, type RecapRange } from './away';
import { foldHistory, type RecapHistory } from './recapHistory';
import type { SessionLog } from './sessionLog';
import { useHistoryRequest, type HistoryAccess } from './useHistoryRequest';

interface Options extends HistoryAccess {
  /** The tab's own log. */
  log: SessionLog;
  /** History the recap has loaded; it saves asking for the same again. */
  recapHistory: RecapHistory | null;
}

export interface HotspotView {
  range: RecapRange;
  logs: SessionLog[];
  /** Collisions before this moment may be missing. */
  since: number;
  /** What is missing can be asked for (load). */
  canLoad: boolean;
  loading: boolean;
}

interface Hotspots {
  hotspots: HotspotView;
  pickHotspots: (range: RecapRange) => void;
}

/**
 * Which time the hotspots card counts, and the logs that cover it. The room's
 * history can be megabytes and the relay limits how much a room may send, so
 * it is loaded only when someone picks a range, not whenever a dashboard opens.
 */
export function useHotspots({ connected, historyHours, socketRef, log, recapHistory }: Options): Hotspots {
  const [range, setRange] = useState<RecapRange>('hour');
  /** Since when this tab has received everything: each connect starts anew. */
  const [link, setLink] = useState(() => ({ connected, since: serverNowSeconds() }));
  if (link.connected !== connected) setLink({ connected, since: connected ? serverNowSeconds() : link.since });
  const liveSince = link.since;
  const [history, setHistory] = useState<RecapHistory | null>(null);
  const [wanted, setWanted] = useState<{ from: number; to: number } | null>(null);

  useHistoryRequest(
    wanted,
    { connected, historyHours, socketRef },
    {
      onAnswer: (events) => {
        if (wanted) setHistory(foldHistory(events, wanted, serverNowSeconds()));
      },
      onNone: () => setWanted(null),
    },
  );

  const { logs, since } = useMemo(
    () => hotspotSource(log, liveSince, [history, recapHistory]),
    [log, liveSince, history, recapHistory],
  );
  const pickHotspots = useCallback(
    (next: RecapRange) => {
      setRange(next);
      const now = serverNowSeconds();
      const { from } = rangeWindow(next, now, now);
      if (from < since) setWanted({ from, to: now });
    },
    [since],
  );
  const answered = wanted != null && history?.from === wanted.from && history.asOf >= liveSince;
  const hasHistory = (historyHours ?? 0) > 0;
  return {
    hotspots: {
      range,
      logs,
      since,
      canLoad: connected && hasHistory && !answered,
      loading: connected && hasHistory && wanted != null && !answered,
    },
    pickHotspots,
  };
}
