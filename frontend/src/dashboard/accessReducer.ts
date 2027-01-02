/**
 * How this dashboard stands with the relay and the room's owners: connected,
 * waiting for approval, refused; whether it owns the room, and who else is
 * waiting. The room's contents are roomReducer.ts.
 *
 * Pure, so it is unit-tested under node --test (tests/unit/access-reducer.test.ts).
 */
import type { E2EState } from '../e2e';
import type { JoinRequest, RoomAccess } from '../types';
import type { ConnStatus } from '../v3/model';
import { patch } from './patch.ts';

/** What this browser holds for the room (roomAccess.ts). */
export interface Credentials {
  /** This tab owns the room: it holds the owner token that POST /rooms returned. */
  isOwner: boolean;
  /** The share link's #invite= secret, if this tab was opened with one. */
  tabInvite: string | null;
}

export interface AccessState extends Credentials {
  status: ConnStatus;
  /** Owners only: the relay's room_access (invite secret, remembered people). */
  access: RoomAccess | null;
  joinRequests: JoinRequest[];
  /** The relay's words while waiting for approval, or after being refused. */
  accessNotice: string | null;
  /** What the decoder could make of the room's frames. */
  e2eState: E2EState;
}

export type AccessAction =
  | { type: 'connecting' }
  | { type: 'connected' }
  | { type: 'disconnected' }
  | { type: 'pending'; notice: string }
  /** Without a notice the relay only closed the socket: its last words stay. */
  | { type: 'refused'; notice?: string }
  | { type: 'room_missing' }
  /** An owner let this dashboard in after it had to wait. */
  | { type: 'approved' }
  /** An owner removed this browser: its invite secret no longer works. */
  | { type: 'revoked' }
  | { type: 'join_request'; request: JoinRequest }
  | { type: 'join_resolved'; requestId: string }
  | { type: 'room_access'; access: RoomAccess }
  | { type: 'e2e'; state: E2EState }
  /** This connection is over for good; the next one starts afresh. */
  | { type: 'reset'; credentials: Credentials };

export function createAccessState(credentials: Credentials): AccessState {
  return {
    ...credentials,
    status: 'connecting',
    access: null,
    joinRequests: [],
    accessNotice: null,
    e2eState: 'off',
  };
}

export function reduceAccess(state: AccessState, action: AccessAction): AccessState {
  switch (action.type) {
    case 'connecting':
      // Pending requests come back in the catch-up.
      return patch(state, { status: 'connecting', joinRequests: [] });
    case 'connected':
    case 'disconnected':
    case 'room_missing':
      return patch(state, { status: action.type });
    case 'pending':
      return patch(state, { status: 'pending', accessNotice: action.notice });
    case 'refused':
      return patch(state, { status: 'refused', accessNotice: action.notice ?? state.accessNotice });
    case 'approved':
      return patch(state, { status: 'connected', accessNotice: null });
    case 'revoked':
      return patch(state, { tabInvite: null });
    case 'join_request':
      if (state.joinRequests.some((r) => r.request_id === action.request.request_id)) return state;
      return patch(state, { joinRequests: [...state.joinRequests, action.request] });
    case 'join_resolved':
      return patch(state, { joinRequests: state.joinRequests.filter((r) => r.request_id !== action.requestId) });
    case 'room_access':
      return patch(state, { access: action.access });
    case 'e2e':
      return patch(state, { e2eState: action.state });
    case 'reset':
      return createAccessState(action.credentials);
  }
}
