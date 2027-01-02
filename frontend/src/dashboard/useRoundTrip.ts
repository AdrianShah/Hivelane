import { useEffect, useState } from 'react';
import { relayHttpOrigin } from '../relayUrl';

/** Relay round trip (GET /readyz) for the Relay number and the sidebar footer. */
const RTT_INTERVAL_MS = 15_000;
const RTT_SAMPLES = 24;

/**
 * Relay round trip: times GET /readyz (cheap, unauthenticated, no room code)
 * every few seconds. `rttMs` is null before the first answer and after a failed one.
 */
export function useRoundTrip(wsUrl: string): { rttMs: number | null; rttHistory: number[] } {
  const [rttMs, setRttMs] = useState<number | null>(null);
  const [rttHistory, setRttHistory] = useState<number[]>([]);
  useEffect(() => {
    let cancelled = false;
    const sample = async () => {
      const started = performance.now();
      try {
        const response = await fetch(`${relayHttpOrigin()}/readyz`, { cache: 'no-store' });
        if (!response.ok) throw new Error(String(response.status));
        await response.text();
        if (cancelled) return;
        const ms = performance.now() - started;
        setRttMs(ms);
        setRttHistory((prev) => [...prev, ms].slice(-RTT_SAMPLES));
      } catch {
        if (!cancelled) setRttMs(null);
      }
    };
    void sample();
    const id = window.setInterval(() => void sample(), RTT_INTERVAL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [wsUrl]);
  return { rttMs, rttHistory };
}
