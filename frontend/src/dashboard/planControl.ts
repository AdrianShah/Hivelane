/**
 * Pausing, resuming and starting the team's plan from a dashboard: who may
 * press what, and what each state means in words. Pure, so it is unit-tested
 * under node --test; usePlanControl.ts sends the requests.
 *
 * The words claim no more than the relay knows. Pausing stops agents from
 * picking up new work on their own; it does not reach into a running agent.
 * Whether somebody lets their agent work on its own stays on their machine, so
 * nothing here says that anyone does.
 */
import type { Brief, BriefReply, BriefRequest, BriefState, Task } from '../types.ts';

export type PlanOp = 'start' | 'pause' | 'resume';

/** The relay also takes the revision a request is about (server/models.py BriefRequest). */
export type PlanRequest = BriefRequest & { base_rev?: number };

/**
 * Starting and resuming name the revision on screen, so an owner cannot set
 * going a plan that replaced it a moment ago. A pause never does: it must work
 * whatever the plan is by now.
 */
export function planRequest(op: PlanOp, rev: number): PlanRequest {
  const id = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  const frame: PlanRequest = { type: 'brief', request_id: `dash-plan-${id}`, op };
  return op === 'pause' ? frame : { ...frame, base_rev: rev };
}

/** How long a request waits for the relay's brief_reply. */
const REPLY_TIMEOUT_MS = 8_000;

/** One request at a time, matched to its brief_reply by request_id. */
export class PlanRequests {
  private waiting: { id: string; settle: (reply: BriefReply | null) => void } | null = null;

  get busy(): boolean {
    return this.waiting !== null;
  }

  /** Send `op` and wait: the relay's reply, null when none came, 'unsent' when `send` could not. */
  ask(
    op: PlanOp,
    rev: number,
    send: (frame: PlanRequest) => boolean,
    timeoutMs = REPLY_TIMEOUT_MS,
  ): Promise<BriefReply | null | 'unsent'> {
    const frame = planRequest(op, rev);
    if (!send(frame)) return Promise.resolve('unsent');
    return new Promise((resolve) => {
      const timer = setTimeout(() => this.settle(null), timeoutMs);
      this.waiting = {
        id: frame.request_id,
        settle: (reply) => {
          clearTimeout(timer);
          resolve(reply);
        },
      };
    });
  }

  /** Take any brief_reply; false when it answers something else (or came too late). */
  answer(reply: BriefReply): boolean {
    if (!this.waiting || reply.request_id !== this.waiting.id) return false;
    this.settle(reply);
    return true;
  }

  private settle(reply: BriefReply | null): void {
    const waiting = this.waiting;
    this.waiting = null;
    waiting?.settle(reply);
  }
}

/**
 * The one thing this dashboard may do about the plan now, or null. Anyone in
 * the room may stop new work; only an owner may set it going.
 */
export function planOp(state: BriefState, isOwner: boolean): PlanOp | null {
  if (state === 'live') return 'pause';
  if (!isOwner) return null;
  return state === 'draft' ? 'start' : 'resume';
}

/** The state a request asks for. */
export function planTarget(op: PlanOp): BriefState {
  return op === 'pause' ? 'paused' : 'live';
}

export const PLAN_OP_LABEL: Record<PlanOp, { idle: string; busy: string; done: string }> = {
  start: { idle: 'Start the plan', busy: 'Starting…', done: 'The plan is live' },
  pause: { idle: 'Pause new work', busy: 'Pausing…', done: 'The plan is paused' },
  resume: { idle: 'Resume', busy: 'Resuming…', done: 'The plan is live again' },
};

export interface PlanWords {
  title: string;
  detail: string;
  /** What is left to say on a page that already names and explains the state. */
  aside: string;
}

const PAUSE_EFFECT =
  'Pausing stops agents from picking up new tasks on their own. It does not interrupt an agent that is already on one.';

export function planWords(state: BriefState): PlanWords {
  switch (state) {
    case 'draft':
      return {
        title: 'The plan is a draft.',
        detail: 'Everyone in the room can see it. Nobody can claim its tasks until it is started.',
        aside: '',
      };
    case 'paused':
      return {
        title: 'The plan is paused.',
        detail:
          'Agents do not pick up new tasks on their own. An agent already on a task carries on with it, and people can still claim tasks by hand.',
        aside: 'An agent already on a task carries on with it.',
      };
    case 'live':
      return { title: 'The plan is live.', detail: PAUSE_EFFECT, aside: PAUSE_EFFECT };
  }
}

/** What someone who does not own the room should know about what comes next. */
export function planOwnerNote(state: BriefState, isOwner: boolean): string | null {
  if (isOwner) return null;
  switch (state) {
    case 'draft':
      return 'On the dashboard, only the room owner can start it.';
    case 'paused':
      return 'On the dashboard, only the room owner can resume it.';
    case 'live':
      return 'Anyone here can pause. On the dashboard, only the room owner can resume.';
  }
}

/** Shown when no brief_reply came: the request may or may not have arrived. */
export const PLAN_NO_ANSWER = 'No answer from the relay, so this may not have gone through. Try again.';
export const PLAN_BUSY = 'Still waiting for the relay to answer the last request.';
export const PLAN_NOT_CONNECTED = 'Not connected to the room, so nothing was sent.';

const MAX_REASON = 80;

/** Why the relay refused, in words. */
export function planRefusal(op: PlanOp, reason: string | undefined): string {
  switch (reason) {
    case 'none':
      return 'This room has no plan any more.';
    case 'not_allowed':
      return op === 'pause'
        ? 'The relay did not let this dashboard pause the plan.'
        : `Only the room owner can ${op} the plan from a dashboard.`;
    case 'invalid':
      // Pausing or resuming a draft: another plan replaced the one on screen.
      return 'That does not fit the plan as it is now. Look at it again.';
    case 'conflict':
      return 'The plan changed in the meantime. Look at it again before you try once more.';
    case 'rate_limited':
      return 'Too fast, try again in a moment.';
    default:
      return typeof reason === 'string' && reason
        ? `The relay refused: ${reason.slice(0, MAX_REASON)}`
        : 'The relay refused.';
  }
}

/**
 * Take the state from an accepted request's reply, so the button does not flick
 * back while the brief_update is still on its way. Only the state: a reply is
 * not decrypted, so its text must not replace text that was.
 */
export function applyBriefReply(prev: Brief | null, answered: Brief | null | undefined): Brief | null {
  if (!prev || !answered || answered.rev !== prev.rev || !(answered.updated_at >= prev.updated_at)) return prev;
  if (answered.state !== 'draft' && answered.state !== 'live' && answered.state !== 'paused') return prev;
  return { ...prev, state: answered.state, updated_at: answered.updated_at, started_at: answered.started_at };
}

/** Changes whenever the plan does: a refusal is about the plan as it was. */
export function planKey(brief: Brief | null): string {
  return brief ? `${brief.rev}:${brief.state}:${brief.updated_at}` : '';
}

/**
 * Whether the strip above a view shows. A draft or paused plan explains why
 * nothing is being picked up, so it shows everywhere; a live one only on the
 * main view, for its Pause button. Not on the Plan view, which places the
 * control itself.
 */
export function planStripShown(brief: Brief | null, view: string): boolean {
  if (!brief || view === 'plan') return false;
  return brief.state !== 'live' || view === 'dashboard';
}

export interface HeldPlanTask {
  task: Task;
  /** Other plan tasks the same member holds. */
  more: number;
}

/**
 * The plan task a member is on, from the tasks they hold (oldest claim first,
 * see claimedBy): the one claimed last. Tasks added by hand are not the plan's.
 */
export function heldPlanTask(claimed: readonly Task[]): HeldPlanTask | null {
  const held = claimed.filter((t) => t.status === 'claimed' && (t.plan_rev ?? 0) > 0);
  const task = held.at(-1);
  return task ? { task, more: held.length - 1 } : null;
}

/** "Plan task T3 · Build the API · +1 more". */
export function heldPlanTaskLabel({ task, more }: HeldPlanTask): string {
  return `Plan task ${task.task_id} · ${task.title || 'encrypted task'}${more > 0 ? ` · +${more} more` : ''}`;
}
