import { useCallback, useEffect, useRef } from 'react';
import type { Vote } from '../detection';
import type {
  DecisionFeedback,
  HoldRelease,
  InviteRotate,
  JoinDecision,
  MemberRevoke,
  Nudge,
  QueueOrder,
  RoomPolicy,
} from '../types';
import type { HeldEdit } from '../v3/model';
import type { AccessAction, AccessState } from './accessReducer';
import { readClock } from './clock';
import type { RelayPaths } from './relayPaths';
import type { RoomAction, RoomState } from './roomReducer';

const DEFAULT_PING = 'Check the Hivelane dashboard: a teammate needs a word about your edit.';

interface Options {
  admission: AccessState;
  room: RoomState;
  paths: RelayPaths;
  /** The room's socket while it is open. */
  openSocket: () => WebSocket | null;
  updateRoom: (action: RoomAction) => void;
  updateAccess: (action: AccessAction) => void;
  showToast: (message: string) => void;
}

/**
 * What a person's click sends to the relay: the owner's say over who comes in
 * and over held edits, and votes on decisions. Each says in a toast what
 * happened, or why nothing was sent.
 */
export function useRoomCommands({ admission, room, paths, openSocket, updateRoom, updateAccess, showToast }: Options) {
  const { status, isOwner, access } = admission;

  const liveSocket = (): WebSocket | null => {
    const ws = openSocket();
    if (!ws) showToast('Not connected, try again');
    return ws;
  };

  const sendAccessFrame = (frame: JoinDecision | RoomPolicy | InviteRotate | MemberRevoke): boolean => {
    const ws = liveSocket();
    if (!ws) return false;
    ws.send(JSON.stringify(frame));
    return true;
  };

  /** Owner resolve actions (hold_release, queue_order, nudge). */
  const sendOwnerFrame = (frame: HoldRelease | QueueOrder | Nudge, done: string): boolean => {
    if (!isOwner) {
      showToast('Only the room owner can do that');
      return false;
    }
    if (status !== 'connected') {
      showToast('Not connected, try again');
      return false;
    }
    const ws = liveSocket();
    if (!ws) return false;
    ws.send(JSON.stringify(frame));
    showToast(done);
    return true;
  };

  const decideJoin = (requestId: string, approve: boolean) => {
    if (!sendAccessFrame({ type: 'join_decision', request_id: requestId, approve })) return;
    // The relay confirms with join_resolved; drop it here at once anyway.
    updateAccess({ type: 'join_resolved', requestId });
  };

  const setApprovalPolicy = (value: boolean) => {
    if (sendAccessFrame({ type: 'room_policy', require_approval: value })) {
      showToast(
        value
          ? 'Joining now needs your approval, invite link or not'
          : access?.invite_required
            ? 'People with the invite link come straight in again'
            : 'Anyone with the code can join',
      );
    }
  };

  const rotateInvite = () => {
    if (sendAccessFrame({ type: 'invite_rotate' })) {
      showToast('New invite link made; links sent before now only ask to join');
    }
  };

  const revokeMember = (memberId: string) => {
    if (sendAccessFrame({ type: 'member_revoke', member_id: memberId })) {
      showToast('Removed: they need a fresh link or your approval to come back');
    }
  };

  const releaseHold = (h: HeldEdit): boolean => {
    const sent = sendOwnerFrame(
      { type: 'hold_release', decision_id: h.decision_id },
      `Released ${h.user_id}'s hold on ${h.file_path}`,
    );
    if (sent) updateRoom({ type: 'released', userId: h.user_id, clock: readClock() });
    return sent;
  };

  const goFirst = (filePath: string, userId: string): boolean => {
    const relayPath = paths.relayPath(filePath);
    return sendOwnerFrame(
      { type: 'queue_order', file_path: relayPath, repo_id: paths.repoOf(relayPath), first_user_id: userId },
      `${userId} goes first on ${filePath}`,
    );
  };

  // Ping text is not end-to-end encrypted, so an e2e room sends none (it
  // can name a file); the agent's daemon words the notice itself.
  const ping = (userId: string, text?: string): boolean =>
    sendOwnerFrame(
      { type: 'nudge', to_user_id: userId, text: room.roomSettings?.e2e ? '' : (text ?? DEFAULT_PING) },
      `Pinged ${userId}`,
    );

  const sendVoteNow = (decisionId: string, vote: Vote) => {
    if (room.myVotes[decisionId]) return;
    const ws = openSocket();
    if (!ws || status !== 'connected') {
      // While a dashboard awaits approval the relay drops its frames: say so.
      showToast(status === 'pending' ? 'Waiting for approval, vote not sent' : 'Not connected, vote not sent');
      return;
    }
    const frame: DecisionFeedback = { type: 'decision_feedback', decision_id: decisionId, useful: vote === 'useful' };
    ws.send(JSON.stringify(frame));
    updateRoom({ type: 'vote', decisionId, vote });
  };
  // A stable identity for memoized lanes and timeline rows; calls the latest closure.
  const sendVoteRef = useRef(sendVoteNow);
  useEffect(() => {
    sendVoteRef.current = sendVoteNow;
  });
  const sendVote = useCallback((decisionId: string, vote: Vote) => sendVoteRef.current(decisionId, vote), []);

  return { decideJoin, setApprovalPolicy, rotateInvite, revokeMember, releaseHold, goFirst, ping, sendVote };
}
