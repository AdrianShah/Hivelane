import { useCallback, useEffect, useRef, useState } from 'react';
import type { Brief, BriefReply } from '../types';
import {
  PLAN_BUSY,
  PLAN_NO_ANSWER,
  PLAN_NOT_CONNECTED,
  PlanRequests,
  planKey,
  planRefusal,
  planTarget,
  type PlanOp,
  type PlanRequest,
} from './planControl';

/** What v3/PlanControls.tsx needs, wherever it is placed. */
export interface PlanControl {
  brief: Brief | null;
  isOwner: boolean;
  connected: boolean;
  /** The request on its way, if any. */
  pending: PlanOp | null;
  /** Why the last request did not go through, until the plan changes. */
  refusal: string | null;
  /** Send one request. Resolves to why it failed, or null once accepted. */
  run: (op: PlanOp) => Promise<string | null>;
}

interface Options {
  brief: Brief | null;
  isOwner: boolean;
  connected: boolean;
  /** Put a frame on the room's socket; false when it could not be sent. */
  send: (frame: PlanRequest) => boolean;
}

/**
 * Sends pause / start / resume one at a time and tracks the answer. The brief
 * itself comes from the caller. `onReply` is stable, takes every brief_reply
 * and says whether it answered this control's request.
 */
export function usePlanControl({ brief, isOwner, connected, send }: Options): {
  control: PlanControl;
  onReply: (reply: BriefReply) => boolean;
} {
  const [pending, setPending] = useState<PlanOp | null>(null);
  const [refused, setRefused] = useState<{ key: string; text: string } | null>(null);
  const [requests] = useState(() => new PlanRequests());
  // Read when an answer comes, which is some renders after the press.
  const briefRef = useRef(brief);
  useEffect(() => {
    briefRef.current = brief;
  });

  const onReply = useCallback((reply: BriefReply) => requests.answer(reply), [requests]);

  const run = async (op: PlanOp): Promise<string | null> => {
    if (requests.busy) return PLAN_BUSY;
    setRefused(null);
    setPending(op);
    const reply = await requests.ask(op, brief?.rev ?? 0, (frame) => connected && send(frame));
    setPending(null);
    let failed: string | null = null;
    if (reply === 'unsent') failed = PLAN_NOT_CONNECTED;
    else if (reply && !reply.ok) failed = planRefusal(op, reply.reason);
    // The reply got lost, but the plan did change.
    else if (!reply && briefRef.current?.state !== planTarget(op)) failed = PLAN_NO_ANSWER;
    if (failed) setRefused({ key: planKey(briefRef.current), text: failed });
    return failed;
  };

  return {
    control: {
      brief,
      isOwner,
      connected,
      pending,
      refusal: refused && refused.key === planKey(brief) ? refused.text : null,
      run,
    },
    onReply,
  };
}
