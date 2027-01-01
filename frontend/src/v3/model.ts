/**
 * What the v3 shell and its views read. App.tsx owns every piece of state and
 * the relay connection (dashboard/relayConnection.ts); it hands the views this
 * one object, so views stay presentational and know nothing of the socket.
 */
import type { ExplorationTotals } from '../dashboard/exploration';
import type { AppView } from '../components/Sidebar';
import type { FeedbackMap, Vote } from '../detection';
import type { LaneDerived } from '../dashboard/laneFacts';
import type { LaneState } from '../dashboard/laneState';
import type { PreventionSummary } from '../dashboard/prevented';
import type { RecapRange } from '../dashboard/recap';
import type { SessionLog } from '../dashboard/sessionLog';
import type { PlanControl } from '../dashboard/usePlanControl';
import type { RoomStats } from '../dashboard/stats';
import type { RecapView } from '../dashboard/useAwayRecap';
import type { HotspotView } from '../dashboard/useHotspots';
import type {
  AgentKind,
  ConflictAlert,
  EditDecision,
  FileChange,
  MergeOrder,
  NegotiationThread,
  PendingFile,
  PlanUpdate,
  RoomAccess,
  RoomSettingsUpdate,
  Task,
} from '../types';

export type ConnStatus = 'connecting' | 'connected' | 'disconnected' | 'room_missing' | 'pending' | 'refused';

export const CONN_LABEL: Record<ConnStatus, string> = {
  connecting: 'Connecting',
  connected: 'Live',
  disconnected: 'Offline',
  room_missing: 'Room gone',
  pending: 'Awaiting approval',
  refused: 'Not admitted',
};

/** One lane as the v3 views see it. */
export interface LaneView {
  id: string;
  agent: AgentKind;
  state: LaneState;
  color: string;
  intent: string | null;
  caption: string | null;
  prompt: string | null;
  changes: FileChange[];
  decisions: EditDecision[];
  plan: PlanUpdate | null;
  /** Files changed but not pushed yet, across the lane's repos, oldest first. */
  pendingFiles: PendingFile[];
  /** A report was cut at its cap: there are more than pendingFiles shows. */
  pendingTruncated: boolean;
  branch: string;
  /** Relay name of the lane this subagent belongs to; "" for a main session. */
  parent: string;
  /** The subagent's type (Explore, general-purpose, ...); "" for a main session. */
  subagentType: string;
  /** The linked git worktree this lane works in; "" for the main checkout. */
  worktree: string;
  offlineSince: number | null;
  derived: LaneDerived;
  /** Relay timestamps (seconds) of this lane's edits this session. */
  editTimes: number[];
  /** The file it touched last, if any. */
  currentFile: string | null;
  inConflict: boolean;
  claimedTasks: Task[];
  /** This lane's agent plan (its todo list as room tasks): the step it is on and how far it is. */
  planProgress: { current: Task | null; done: number; total: number } | null;
}

/** An edit Hivelane is holding right now (blocked, not released). */
export interface HeldEdit {
  decision_id: string;
  user_id: string;
  file_path: string;
  others: string[];
  timestamp: number;
  queue_position: number;
  reason: string;
}

export type ActivityKind = 'join' | 'leave' | 'ping' | 'release' | 'reorder' | 'request';

/** Room events the rail shows besides the session log's collisions. */
export interface ActivityItem {
  id: string;
  kind: ActivityKind;
  text: string;
  timestamp: number;
}

export interface V3Actions {
  navigate: (view: AppView) => void;
  copyLink: () => void;
  copyText: (label: string, text: string) => void;
  newRoom: () => void;
  switchRoom: (code: string) => void;
  leaveRoom: () => void;
  openInvite: () => void;
  openCommand: () => void;
  openShortcuts: () => void;
  openShare: () => void;
  /** Owner resolve actions (Phase 2.5); each returns false when not sent. */
  releaseHold: (held: HeldEdit) => boolean;
  goFirst: (filePath: string, userId: string) => boolean;
  ping: (userId: string, text?: string) => boolean;
  dismissConflict: (conflict: ConflictAlert) => void;
  toast: (message: string) => void;
  showLane: (userId: string) => void;
  vote: (decisionId: string, vote: Vote) => void;
  retryJoin: () => void;
  /** Ask the relay for a fresh merge order now. */
  refreshMergeOrder: () => void;
  /** Recap a stretch of time up to now, or null for the last absence. */
  pickRecap: (range: RecapRange | null) => void;
  dismissRecap: () => void;
  /** Count hotspots over this time, loading the room's history if needed. */
  pickHotspots: (range: RecapRange) => void;
  /** Say which name in the room is yours; "" for none. */
  setMe: (name: string) => void;
}

export interface V3Model {
  roomId: string;
  wsUrl: string;
  view: AppView;
  status: ConnStatus;
  /** Round trip of the latest /readyz, ms; null before the first. */
  rttMs: number | null;
  rttHistory: number[];
  isOwner: boolean;
  /** Your own name in the room, as you told this browser; "" when unknown. */
  me: string;
  settings: RoomSettingsUpdate | null;
  requireApproval: boolean | null;
  /** The link to send teammates: the invite link when this tab knows the
   *  room's invite secret, else the plain room link (which only asks). */
  shareUrl?: string;
  /** Owners only: the relay's room_access (invite link, remembered people). */
  access?: RoomAccess | null;
  accessNotice: string | null;
  lanes: LaneView[];
  onlineIds: string[];
  conflicts: ConflictAlert[];
  conflictHistory: ConflictAlert[];
  held: HeldEdit[];
  log: SessionLog;
  stats: RoomStats;
  prevention: PreventionSummary;
  /** The stretch of time the recap card is about. */
  recap: RecapView;
  /** What the hotspots card counts, and over which time. */
  hotspots: HotspotView;
  /** Shared exploration memory: re-reads avoided, summed over members. */
  exploration: ExplorationTotals;
  feedback: FeedbackMap;
  votes: Record<string, Vote>;
  activity: ActivityItem[];
  totalDiffs: number;
  nowSeconds: number;
  /** "now" in coarse steps, for memoised derivations. */
  laneNow: number;
  tasks: Record<string, Task>;
  /** The relay's suggested landing order for unpushed work; null until answered. */
  mergeOrder: MergeOrder | null;
  /** Agent-to-agent negotiation threads (negotiation_update frames). */
  negotiations: Record<string, NegotiationThread>;
  highlightFile: string | null;
  /** The team's plan state and its pause / start / resume (v3/PlanControls.tsx). */
  plan: PlanControl;
  actions: V3Actions;
}
