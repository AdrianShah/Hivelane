/**
 * The dashboard's live connection to one room: opens the socket, joins as a
 * spectator, keeps it open across drops, and turns the relay's frames into
 * actions for the room and access reducers. It ends when the relay says the
 * room is gone or an owner refuses, or when close() is called.
 *
 * No React here: useRelayConnection.ts ties one of these to App's lifetime,
 * and node --test runs it against a fake socket (tests/unit/relay-connection.test.ts).
 */
import type { BriefReply, FeedEvent, JoinMessage, ServerMessage, TaskReply } from '../types';
import { closeAction } from '../closeCodes.ts';
import { E2EDecoder } from '../e2e.ts';
import { notifyFeedEvent } from '../notifications.ts';
import { Backoff } from '../reconnect.ts';
import { publishHistoryChunk } from '../replay.ts';
import { MEMBER_REVOKED_REASON, isApprovalRefusal } from '../roomAccess.ts';
import { hasSafeKeys } from '../safeKey.ts';
import { observeServerTimestamp } from '../serverClock.ts';
import type { AccessAction, Credentials } from './accessReducer.ts';
import { CatchUp } from './catchUp.ts';
import { readClock } from './clock.ts';
import {
  MERGE_ORDER_DEBOUNCE_MS,
  MERGE_ORDER_RETRY_MS,
  decodeMergeOrder,
  isOurAnswer,
  mergeOrderRequest,
} from './mergeOrder.ts';
import type { RelayPaths } from './relayPaths.ts';
import type { RoomAction } from './roomReducer.ts';
import type { SessionLogAction } from './sessionLog.ts';

/** What this browser holds to get into the room (roomAccess.ts keeps it). */
export interface RoomPass {
  /** The join frame, with whatever is held at this moment. */
  join: () => JoinMessage;
  credentials: () => Credentials;
  rememberMember: (token: string) => void;
  /** An owner removed this browser: what let it in no longer works. */
  forgetMember: () => void;
}

export interface RelayConnectionOptions {
  roomId: string;
  wsUrl: string;
  pass: RoomPass;
  /** The room's passphrase, if this browser has it; frames are decrypted with it. */
  e2eKey: string | null;
  /** Holds the current socket for whoever sends on it; null while there is none. */
  socketRef: { current: WebSocket | null };
  paths: RelayPaths;
  updateRoom: (action: RoomAction) => void;
  updateAccess: (action: AccessAction) => void;
  recordFeedEvent: (action: SessionLogAction) => void;
  onPlanReply: (reply: BriefReply) => boolean;
  onTaskReply: (reply: TaskReply) => void;
  showToast: (message: string) => void;
}

export interface RelayConnection {
  /** Opens this connection's frames, and seals what the dashboard sends. */
  decoder: E2EDecoder;
  /** Ask for merge order advice; a later request replaces one still waiting. */
  requestMergeOrder: (delayMs?: number) => void;
  /** End it for good, and clear everything it put into the state. */
  close: () => void;
}

/** A frame off the socket, or null when it is not JSON. */
export function parseFrame(data: unknown): ServerMessage | null {
  try {
    return JSON.parse(data as string) as ServerMessage;
  } catch {
    // Length only: the frame is untrusted and may be huge or carry control characters.
    console.warn('Invalid WS message', `(${String(data).length} chars)`);
    return null;
  }
}

export function openRelayConnection({
  roomId,
  wsUrl,
  pass,
  e2eKey,
  socketRef,
  paths,
  updateRoom,
  updateAccess,
  recordFeedEvent,
  onPlanReply,
  onTaskReply,
  showToast,
}: RelayConnectionOptions): RelayConnection {
  let cancelled = false;
  let roomMissing = false;
  // Approval-required rooms: held at the door, and then refused (no retry:
  // reconnecting would just queue another request for the owners).
  let awaitingApproval = false;
  let refused = false;
  const e2e = new E2EDecoder(e2eKey, roomId, (state) => {
    if (!cancelled) updateAccess({ type: 'e2e', state });
  });
  // Merge order advice: asked once caught up, again (debounced) after each
  // pending_update, and when the panel's Refresh is pressed.
  let mergeOrderTimer: ReturnType<typeof setTimeout> | undefined;
  const requestMergeOrder = (delayMs = MERGE_ORDER_DEBOUNCE_MS) => {
    if (mergeOrderTimer) clearTimeout(mergeOrderTimer);
    mergeOrderTimer = setTimeout(() => {
      mergeOrderTimer = undefined;
      const ws = socketRef.current;
      if (!cancelled && ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(mergeOrderRequest()));
    }, delayMs);
  };
  // Decryption is async; one chain keeps frames applied in arrival order.
  let e2eChain: Promise<void> = Promise.resolve();
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  const backoff = new Backoff();
  const catchUp = new CatchUp((present) => updateRoom({ type: 'roster', present, clock: readClock() }));

  const applyDecoded = (item: FeedEvent) => {
    e2eChain = e2eChain
      .then(() => e2e.decode(item))
      .then((decoded) => {
        if (cancelled) return;
        paths.note(item, decoded);
        applyFeedEvent(decoded);
      })
      .catch((err: unknown) => console.warn('e2e: could not read a frame', err));
  };

  const applyFeedEvent = (item: FeedEvent) => {
    if (!hasSafeKeys(item as { user_id?: unknown; decision_id?: unknown })) return;
    const live = catchUp.live;
    catchUp.note(item);
    if (live && 'timestamp' in item) {
      // Live traffic, not stored catch-up: calibrates the relay clock.
      observeServerTimestamp((item as { timestamp?: unknown }).timestamp);
    }
    if (item.type === 'room_settings' && catchUp.begin()) updateRoom({ type: 'catch_up' });
    recordFeedEvent(item);
    notifyFeedEvent(roomId, item); // browser notifications (notifications.ts)
    updateRoom({ type: 'event', event: item, live, clock: readClock() });
    if (item.type === 'pending_update') requestMergeOrder();
  };

  const onFrame = (msg: ServerMessage, ws: WebSocket) => {
    switch (msg.type) {
      case 'room_rejected':
        if (msg.reason === MEMBER_REVOKED_REASON) {
          pass.forgetMember();
          updateAccess({ type: 'revoked' });
        }
        if (isApprovalRefusal(msg.reason, awaitingApproval)) {
          refused = true;
          awaitingApproval = false;
          updateAccess({ type: 'refused', notice: msg.reason });
          ws.close();
          break;
        }
        roomMissing = true;
        updateAccess({ type: 'room_missing' });
        showToast(msg.reason);
        ws.close();
        break;

      case 'hivelane_feed':
        for (const item of msg.events) applyDecoded(item);
        break;

      case 'history_chunk':
        // Room history for the replay view or the recap, decoded like live frames.
        void publishHistoryChunk(msg, (item) => e2e.decode(item));
        break;

      case 'user_joined':
      case 'room_settings':
        // The first catch-up frame: the relay admitted this socket.
        if (catchUp.waiting) {
          backoff.reset();
          if (!awaitingApproval) updateAccess({ type: 'connected' });
          requestMergeOrder();
        }
        applyDecoded(msg);
        break;

      case 'user_left':
      case 'activity_update':
      case 'conflict_alert':
      case 'intent_update':
      case 'edit_decision':
      case 'plan_update':
      case 'pending_update':
      case 'exploration_update':
      case 'decision_feedback_update':
      case 'outcome_ledger_update':
      case 'room_policy_update':
      case 'task_update':
      case 'negotiation_update':
      case 'brief_update':
      case 'nudged':
      case 'hold_released':
      case 'queue_reordered':
        // Catch-up frames still arrive as individual messages via send().
        applyDecoded(msg);
        break;

      case 'task_reply':
        onTaskReply(msg);
        break;

      case 'brief_reply':
        if (onPlanReply(msg) && msg.ok) updateRoom({ type: 'brief_reply', brief: msg.brief });
        break;

      case 'merge_order':
        if (!isOurAnswer(msg)) break;
        if (msg.reason === 'rate_limited') {
          requestMergeOrder(MERGE_ORDER_RETRY_MS);
          break;
        }
        e2eChain = e2eChain
          .then(() => decodeMergeOrder(msg, e2e))
          .then((decoded) => {
            if (!cancelled) updateRoom({ type: 'merge_order', order: decoded });
          })
          .catch((err: unknown) => console.warn('e2e: could not read the merge order', err));
        break;

      case 'join_pending':
        awaitingApproval = true;
        updateAccess({ type: 'pending', notice: msg.reason });
        break;

      case 'join_resolved':
        if (awaitingApproval) {
          // Our own request: an owner let this dashboard in.
          awaitingApproval = false;
          updateAccess({ type: 'approved' });
        }
        updateAccess({ type: 'join_resolved', requestId: msg.request_id });
        break;

      case 'join_request':
        updateAccess({ type: 'join_request', request: msg });
        break;

      case 'member_token':
        // Let in (approved, or by invite link): remembered, so a reload
        // or a reconnect is not asked again.
        pass.rememberMember(msg.token);
        break;

      case 'room_access':
        updateAccess({ type: 'room_access', access: msg });
        break;

      case 'rate_limited':
        console.warn('rate_limited:', String(msg.reason).slice(0, 200));
        backoff.retryAfter(msg.retry_after);
        break;

      case 'name_rejected':
        console.warn('name_rejected:', String(msg.reason).slice(0, 200));
        break;
    }
  };

  const connect = () => {
    if (cancelled || roomMissing || refused) return;

    updateAccess({ type: 'connecting' });
    catchUp.restart();
    const ws = new WebSocket(wsUrl);
    socketRef.current = ws;
    ws.onopen = () => {
      if (cancelled) {
        ws.close();
        return;
      }
      // Not "connected" yet: the relay accepts a socket before it may
      // reject it (rate limit, approval). The backoff resets and the status
      // turns live on the first catch-up frame (room_settings).
      awaitingApproval = false;
      ws.send(JSON.stringify(pass.join()));
    };

    ws.onmessage = (event) => {
      const msg = parseFrame(event.data);
      if (msg) onFrame(msg, ws);
    };

    ws.onclose = (event) => {
      if (cancelled) return;
      catchUp.stop();
      socketRef.current = null;
      // closeCodes.ts: 1013 (slow socket dropped) and 4408 (join timeout)
      // are transient and fall through to a backed-off reconnect.
      const action = closeAction(event.code);
      if (refused || action === 'refused') {
        refused = true;
        updateAccess({ type: 'refused' });
        return;
      }
      if (roomMissing || action === 'room_missing') {
        roomMissing = true;
        updateAccess({ type: 'room_missing' });
        return;
      }
      updateAccess({ type: 'disconnected' });
      retryTimer = setTimeout(connect, backoff.next());
    };

    ws.onerror = () => {
      ws.close();
    };
  };

  connect();

  const close = () => {
    cancelled = true;
    if (retryTimer) clearTimeout(retryTimer);
    catchUp.stop();
    if (mergeOrderTimer) clearTimeout(mergeOrderTimer);
    socketRef.current?.close();
    socketRef.current = null;
    // The next connection replays the room, so nothing from this one may
    // leak into it (lanes, conflicts, votes, scopes, owner state).
    updateRoom({ type: 'reset' });
    recordFeedEvent({ type: 'reset' });
    updateAccess({ type: 'reset', credentials: pass.credentials() });
    paths.clear();
  };

  return { decoder: e2e, requestMergeOrder, close };
}
