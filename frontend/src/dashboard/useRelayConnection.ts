import { useEffect, type RefObject } from 'react';
import {
  forgetInviteSecret,
  forgetMemberToken,
  inviteSecret,
  ownerToken,
  rememberMemberToken,
  spectatorJoin,
} from '../roomAccess';
import {
  openRelayConnection,
  type RelayConnection,
  type RelayConnectionOptions,
  type RoomPass,
} from './relayConnection';

function roomPass(roomId: string): RoomPass {
  return {
    join: () => spectatorJoin(roomId),
    credentials: () => ({ isOwner: ownerToken(roomId) != null, tabInvite: inviteSecret(roomId) }),
    rememberMember: (token) => rememberMemberToken(roomId, token),
    forgetMember: () => {
      forgetMemberToken(roomId);
      forgetInviteSecret(roomId);
    },
  };
}

interface Options extends Omit<RelayConnectionOptions, 'pass'> {
  /** The connection of the moment, for what is done on it later; null between two. */
  connectionRef: RefObject<RelayConnection | null>;
  /** Bumped by "Ask again" to connect anew after a refusal. */
  joinAttempt: number;
}

/**
 * Keeps one relay connection open while App shows a room. A new room key or
 * "Ask again" closes it, which clears the room's state, and opens the next:
 * the relay's catch-up is then decrypted with the new key. A dropped socket is
 * the connection's own business (relayConnection.ts) and ends nothing here.
 *
 * Every callback must be stable: a new one would close the socket and connect
 * again. App mounts once per room (RoomRoute keys it by code), so the state
 * starts empty for the first connection.
 */
export function useRelayConnection({
  connectionRef,
  joinAttempt,
  roomId,
  wsUrl,
  e2eKey,
  socketRef,
  paths,
  updateRoom,
  updateAccess,
  recordFeedEvent,
  onPlanReply,
  onTaskReply,
  showToast,
}: Options): void {
  useEffect(() => {
    const connection = openRelayConnection({
      roomId,
      wsUrl,
      pass: roomPass(roomId),
      e2eKey,
      socketRef,
      paths,
      updateRoom,
      updateAccess,
      recordFeedEvent,
      onPlanReply,
      onTaskReply,
      showToast,
    });
    connectionRef.current = connection;
    return () => {
      connectionRef.current = null;
      connection.close();
    };
  }, [
    connectionRef,
    joinAttempt,
    roomId,
    wsUrl,
    e2eKey,
    socketRef,
    paths,
    updateRoom,
    updateAccess,
    recordFeedEvent,
    onPlanReply,
    onTaskReply,
    showToast,
  ]);
}
