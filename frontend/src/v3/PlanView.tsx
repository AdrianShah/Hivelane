import { useMemo, type ReactNode } from 'react';
import Bee from '../components/Bee';
import Icon from '../components/Icon';
import { isLockedBrief, plainText } from '../dashboard/briefReducer';
import { relativeTime } from '../dashboard/people';
import { PLAN_STATES, planSummary, type PlanLink, type PlanRow, type PlanSummary, type PlanTaskState } from '../dashboard/planTasks';
import { leaseLabel } from '../dashboard/taskReducer';
import { LOCKED_TEXT, UNREADABLE_TEXT, isHashed } from '../e2e';
import type { Brief, BriefState, Task } from '../types';
import { PageHead } from './Views';
import './plan.css';

interface PlanViewProps {
  /** The room's brief (brief_update frames, roomReducer.ts); null when there is none. */
  brief: Brief | null;
  tasks: Record<string, Task>;
  nowSeconds: number;
  connected: boolean;
  onCopy: (label: string, text: string) => void;
  /** Buttons that act on the plan (pause, resume), shown under the headline. */
  controls?: ReactNode;
}

const STATE_LABEL: Record<PlanTaskState, string> = {
  draft: 'Draft',
  ready: 'Ready',
  working: 'Being worked on',
  waiting: 'Waiting',
  done: 'Done, not landed',
  landed: 'Done',
  cancelled: 'Cancelled',
};

const BRIEF_STATE: Record<BriefState, { label: string; dot: string; text: string }> = {
  draft: {
    label: 'Draft',
    dot: 'is-idle',
    text: 'Everyone can read it, nobody can claim its tasks yet. Start it with hivelane kickoff start.',
  },
  live: { label: 'Live', dot: 'is-live', text: 'Its tasks can be claimed as they become ready.' },
  paused: {
    label: 'Paused',
    dot: 'is-warn',
    text: 'Agents working on their own claim nothing new. People can still claim tasks by hand.',
  },
};

const KICKOFF_PROMPT =
  'Use Hivelane to kick off our project. Ask me what we are building, then write a short brief ' +
  '(goal, stack, constraints, what is out of scope, and the API routes and data shapes the parts share) ' +
  'and split the work into tasks, one area each. Publish it as a draft with hivelane kickoff publish.';

/** "Done" when nothing tracks landing, "Landed" when it is on the shared branch. */
function stateLabel(state: PlanTaskState, landing: string | undefined): string {
  return state === 'landed' && landing ? 'Landed' : STATE_LABEL[state];
}

function StateMark({ state }: { state: PlanTaskState }) {
  return (
    <span className={`v3-plan-mark is-${state}`} aria-hidden="true">
      {state === 'landed' ? <Icon name="check" size={11} /> : null}
    </span>
  );
}

const rowId = (taskId: string) => `plan-task-${taskId}`;

function jumpTo(taskId: string) {
  const row = document.getElementById(rowId(taskId));
  row?.scrollIntoView({ block: 'center' });
  row?.focus({ preventScroll: true });
}

/** A sealed title: its own row says so once, the chips pointing at it need only the id. */
const isSealed = (title: string) => title === LOCKED_TEXT || title === UNREADABLE_TEXT;

/** "api/", or the placeholder of an area this dashboard cannot read (e2e.ts name()). */
function areaName(area: string): string {
  const name = plainText(area, 200);
  return /^(🔒|can't decrypt)/u.test(name) ? name : `${name}/`;
}

function LinkChip({ link: { title: fullTitle, ...link } }: { link: PlanLink }) {
  const name = isSealed(fullTitle) ? '' : fullTitle;
  const state = link.state ? STATE_LABEL[link.state].toLowerCase() : 'no longer listed';
  const content = (
    <>
      <StateMark state={link.state ?? 'cancelled'} />
      <span className="v3-mono">{plainText(link.id, 16)}</span>
      {name ? <span className="v3-plan-chip__title">{name}</span> : null}
      <span className="sr-only">({state})</span>
    </>
  );
  const title = `${name || link.id}: ${state}`;
  return link.listed ? (
    <button type="button" className="v3-plan-chip" title={title} onClick={() => jumpTo(link.id)}>
      {content}
    </button>
  ) : (
    <span className="v3-plan-chip" title={title}>
      {content}
    </span>
  );
}

function Links({ label, links }: { label: string; links: PlanLink[] }) {
  if (links.length === 0) return null;
  return (
    <div className="v3-plan-links">
      <span className="v3-label">{label}</span>
      <ul>
        {links.map((link) => (
          <li key={link.id}>
            <LinkChip link={link} />
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Who has it, or where the finished work is. */
function rowFacts({ task, state }: PlanRow, nowSeconds: number): string {
  const facts: string[] = [];
  if (state === 'working') {
    facts.push(plainText(task.claimer, 64) || 'someone', leaseLabel(task, nowSeconds));
  } else if (state === 'done' || state === 'landed') {
    if (task.claimer) facts.push(plainText(task.claimer, 64));
    // The number only: the dashboard is never told which GitHub repo this is,
    // so any link would rest on a teammate's text.
    if (task.pr) facts.push(`PR #${task.pr}`);
    else if (task.branch && !isHashed(task.branch)) facts.push(plainText(task.branch, 120));
    facts.push(relativeTime(task.updated_at, nowSeconds));
  } else if (task.suggested_for) {
    facts.push(`suggested for ${plainText(task.suggested_for, 64)}`);
  }
  return facts.filter(Boolean).join(' · ');
}

function TaskRow({ row, nowSeconds }: { row: PlanRow; nowSeconds: number }) {
  const { task, state } = row;
  const held = row.after.filter((l) => !l.settled);
  const settled = row.after.filter((l) => l.settled);
  const facts = rowFacts(row, nowSeconds);
  const covers = [...(task.areas ?? []).slice(1).map(areaName), ...task.files.map((file) => plainText(file, 300))];
  const check = plainText(task.check, 500);
  return (
    <li id={rowId(task.task_id)} tabIndex={-1} className={`v3-plan-row is-${state}`}>
      <StateMark state={state} />
      <div className="v3-plan-row__main">
        <div className="v3-plan-row__head">
          <p className="v3-plan-row__title">
            <span className="v3-mono v3-muted">{task.task_id}</span> {row.title}
          </p>
          <span className="v3-plan-row__state">{stateLabel(state, task.landing)}</span>
        </div>
        {facts ? <p className="v3-label">{facts}</p> : null}
        <Links label="Waits for" links={held} />
        <Links label="After" links={settled} />
        <Links label="Unlocks" links={row.unlocks} />
        {row.body || covers.length || check ? (
          <details className="v3-plan-more">
            <summary className="v3-label">Details</summary>
            {row.body ? <p className="v3-plan-text">{row.body}</p> : null}
            {covers.length ? (
              <p className="v3-label">
                Covers <span className="v3-mono">{covers.join(', ')}</span>
              </p>
            ) : null}
            {check ? (
              <p className="v3-label">
                Check before done <code>{check}</code>
              </p>
            ) : null}
          </details>
        ) : null}
      </div>
    </li>
  );
}

function Progress({ summary, landing }: { summary: PlanSummary; landing: string | undefined }) {
  const shown = PLAN_STATES.filter((state) => summary.counts[state] > 0);
  return (
    <div className="v3-plan-progress">
      <div className="v3-plan-bar" aria-hidden="true">
        {shown.map((state) => (
          <span key={state} className={`is-${state}`} style={{ flexGrow: summary.counts[state] }} />
        ))}
      </div>
      <ul className="v3-legend m-0 p-0 list-none" aria-label="Tasks by state">
        {shown.map((state) => (
          <li key={state} className="inline-flex items-center gap-1.5">
            <StateMark state={state} />
            {stateLabel(state, landing)} <span className="v3-mono">{summary.counts[state]}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function TextSection({ title, text }: { title: string; text: string }) {
  if (!text) return null;
  return (
    <section className="v3-section">
      <h2 className="v3-title">{title}</h2>
      <p className="v3-plan-text">{text}</p>
    </section>
  );
}

function EmptyPlan({ connected, onCopy }: { connected: boolean; onCopy: PlanViewProps['onCopy'] }) {
  const steps = [
    {
      title: 'Tell your agent the idea',
      command: KICKOFF_PROMPT,
      label: 'Agent prompt',
      body: 'Paste this into the coding agent you already use. It writes the brief and the tasks from what you tell it.',
    },
    {
      title: 'Or start from notes',
      command: 'hivelane kickoff --from notes.txt',
      label: 'Command',
      body: 'A transcript of the team talking works too. It prints the notes with instructions for your agent.',
    },
    {
      title: 'Read the draft here, then start it',
      command: 'hivelane kickoff start',
      label: 'Command',
      body: 'Nobody can claim a task until someone starts the plan, so there is time to change it first.',
    },
  ];
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main v3-enter">
        <PageHead
          title={connected ? 'No plan yet.' : 'No plan to show.'}
          sub={
            connected
              ? 'Explain what you are building once. The team gets a shared brief and a list of tasks, and every agent works from the same page.'
              : 'This dashboard is not connected to the room. If the team has a plan, it shows up here once it is.'
          }
        />
        <section className="v3-section" style={{ maxWidth: 760 }}>
          <ol className="v3-steps">
            {steps.map((step) => (
              <li key={step.title}>
                <div>
                  <h3>{step.title}</h3>
                  <div className="v3-copy v3-copy--wrap">
                    <code>{step.command}</code>
                    <button
                      type="button"
                      className="v3-btn v3-btn--ghost v3-btn--sm"
                      aria-label={`Copy: ${step.title}`}
                      onClick={() => onCopy(step.label, step.command)}
                    >
                      <Icon name="copy" size={14} /> Copy
                    </button>
                  </div>
                  <p>{step.body}</p>
                </div>
              </li>
            ))}
          </ol>
        </section>
      </div>
    </div>
  );
}

/**
 * What the team is building and how far it is: the brief its agents work
 * from, and its tasks by area with what each one waits for. Everything here
 * was written by teammates or their agents, so it is only ever text.
 */
export default function PlanView({ brief, tasks, nowSeconds, connected, onCopy, controls }: PlanViewProps) {
  const summary = useMemo(() => planSummary(tasks), [tasks]);
  if (!brief) return <EmptyPlan connected={connected} onCopy={onCopy} />;

  const locked = isLockedBrief(brief);
  const state = BRIEF_STATE[brief.state];
  const landing = brief.landing;
  return (
    <div className="v3-grid">
      <div className="v3-main v3-enter">
        <PageHead
          title={
            <>
              <span className={`v3-dot v3-headline__tone ${state.dot}`} aria-hidden="true" />
              {locked ? 'This plan is encrypted.' : brief.title || 'Untitled plan'}
            </>
          }
          sub={
            <>
              <strong className="v3-plan-state">{state.label}.</strong> {state.text}
            </>
          }
        >
          {controls}
        </PageHead>

        {locked ? (
          <section className="v3-section">
            <div className="v3-listening">
              <Bee state="blocked" accent="var(--v3-accent)" size={40} />
              <div>
                <p className="m-0 font-medium">{brief.title}</p>
                <p className="m-0 v3-label">
                  The brief is readable only with the room key. Paste it in the bar at the top; it stays in this tab.
                </p>
              </div>
            </div>
          </section>
        ) : (
          <>
            <TextSection title="The idea" text={brief.goal} />
            {brief.contracts ? (
              <section className="v3-section">
                <div className="v3-section__head">
                  <h2 className="v3-title" id="plan-contracts">
                    Contracts
                  </h2>
                  <button
                    type="button"
                    className="v3-btn v3-btn--ghost v3-btn--sm"
                    onClick={() => onCopy('Contracts', brief.contracts)}
                  >
                    <Icon name="copy" size={14} /> Copy
                  </button>
                </div>
                {/* Focusable, so the keyboard can scroll it. */}
                <pre className="v3-plan-contracts" tabIndex={0} role="region" aria-labelledby="plan-contracts">
                  {brief.contracts}
                </pre>
              </section>
            ) : null}
          </>
        )}

        <section className="v3-section">
          <div className="v3-section__head">
            <h2 className="v3-title">Tasks</h2>
            <span className="v3-label">
              {summary.finished} of {summary.total} {landing ? 'landed' : 'done'}
              {summary.counts.cancelled ? `, ${summary.counts.cancelled} cancelled` : ''}
            </span>
          </div>
          {summary.total === 0 ? (
            <p className="v3-label">This plan has no tasks.</p>
          ) : (
            <>
              <Progress summary={summary} landing={landing} />
              {summary.areas.map((group, index) => (
                <section key={group.area} className="v3-plan-area" aria-labelledby={`plan-area-${index}`}>
                  <h3 className="v3-plan-area__name" id={`plan-area-${index}`}>
                    {group.area ? <span className="v3-mono">{areaName(group.area)}</span> : 'No area'}
                    <span className="v3-label">
                      {group.finished}/{group.rows.length}
                    </span>
                  </h3>
                  <ul className="v3-lanes">
                    {group.rows.map((row) => (
                      <TaskRow key={row.task.task_id} row={row} nowSeconds={nowSeconds} />
                    ))}
                  </ul>
                </section>
              ))}
            </>
          )}
        </section>
      </div>

      <aside className="v3-rail" aria-label="About this plan">
        <section className="v3-section">
          <h2 className="v3-title">Written by</h2>
          <p className="v3-plan-text">{brief.author || 'Unknown'}</p>
          <p className="v3-label">
            {brief.author_bound ? '' : 'The relay could not confirm this name. '}
            Revision {brief.rev}, changed {relativeTime(brief.updated_at, nowSeconds)}
            {brief.started_at ? `, started ${relativeTime(brief.started_at, nowSeconds)}` : ''}.
          </p>
          {landing ? (
            <p className="v3-label">
              {landing === 'pr' ? 'Work lands through pull requests.' : 'Work lands by pushing to the shared branch.'}
            </p>
          ) : null}
        </section>
        {locked ? null : (
          <>
            <TextSection title="Stack" text={brief.stack} />
            <TextSection title="Constraints" text={brief.constraints} />
            <TextSection title="Out of scope" text={brief.out_of_scope} />
          </>
        )}
      </aside>
    </div>
  );
}
