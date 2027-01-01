/**
 * What a recap is made of. Apart from the code because two modules share it:
 * recap.ts fills these in, recapText.ts puts them into words.
 */
import type { ConflictAlert, PendingFile, Task } from '../types';
import type { RecapTask } from './recapTasks.ts';
import type { SessionLog, TimelineKind } from './sessionLog.ts';

export interface RecapCollision {
  key: string;
  kind: TimelineKind;
  /** Decisions: the person held or warned. Conflicts: everyone involved. */
  users: string[];
  /** Decisions: the people whose work caused it. */
  others: string[];
  /** Latest first. */
  files: string[];
  count: number;
  /** Latest sighting while away. */
  timestamp: number;
  /** Still held, or still overlapping, right now. */
  active: boolean;
  /** Why, as the relay last put it; "" when it did not say. */
  reason: string;
}

/** What to look up for one line of the recap. */
export interface RecapDetail {
  /** Whose edits. */
  users: string[];
  /** Full paths. */
  files: string[];
  /** The latest edit up to this moment is the one meant. */
  until: number;
  reason?: string;
}

export interface RecapPerson {
  user_id: string;
  edits: number;
  /** Most recently edited first. */
  files: string[];
  /** What they last said they were doing while away, if anything. */
  intent: string | null;
}

export interface RecapPlan {
  user_id: string;
  summary: string;
  files: string[];
}

/** Something that touches your own work. */
export interface RecapForYou {
  key: string;
  kind: TimelineKind | 'change' | 'elsewhere' | 'plan' | 'task';
  text: string;
  /** Still held, or still overlapping, right now. */
  active: boolean;
  /** How to say so, "" when `text` already does. */
  still: string;
  /** Null for a plan, which is not an event to date. */
  timestamp: number | null;
  detail: RecapDetail;
}

export interface Recap {
  edits: number;
  files: number;
  held: number;
  overlaps: number;
  warned: number;
  /** What touches your work, most pressing first; null when we do not know who you are. */
  forYou: RecapForYou[] | null;
  /** What was finished, landed, started, cancelled or added, in that order. */
  tasks: RecapTask[];
  /** The others. Still active first, then holds, overlaps and warnings, newest first. */
  collisions: RecapCollision[];
  /** Most edits first. */
  people: RecapPerson[];
  plans: RecapPlan[];
  /** Some of what happened is missing (a dropped connection, or a full log). */
  partial: boolean;
}

export interface RecapContext {
  /** Edits held right now. */
  held: { decision_id: string }[];
  /** Overlaps live right now. */
  conflicts: Pick<ConflictAlert, 'users' | 'file_path'>[];
  /** Everyone's latest intent, for those who stated it before the log begins. */
  intents: SessionLog['intents'];
  /** Your name in the room; "" when unknown. */
  me: string;
  /** Your unpushed changes. */
  unpushed: Pick<PendingFile, 'path' | 'symbols'>[];
  /** The room's tasks as they are now. */
  tasks: Record<string, Task>;
  nowSeconds: number;
}
