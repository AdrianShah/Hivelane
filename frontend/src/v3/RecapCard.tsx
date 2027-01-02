import { useMemo, useState, type ReactNode } from 'react';
import Icon from '../components/Icon';
import type { AwayWindow, RecapRange } from '../dashboard/away';
import { buildRecap, collisionDetail, taskDetail } from '../dashboard/recap';
import { recapSource } from '../dashboard/recapHistory';
import {
  collisionText,
  personText,
  planText,
  recapSummary,
  recapText,
  stillText,
} from '../dashboard/recapText';
import type { RecapForYou } from '../dashboard/recapTypes';
import { landingText, taskText, type RecapTaskKind } from '../dashboard/recapTasks';
import { isMine } from '../dashboard/identity';
import { formatDuration } from '../dashboard/stats';
import { oneLine, taskResult } from '../dashboard/taskReducer';
import MePicker from './MePicker';
import RecapLine, { type RecapDot } from './RecapLine';
import type { V3Model } from './model';

/** Lines shown per group until someone asks for the rest. */
const MAX_FOR_YOU = 5;
const MAX_TASKS = 4;
const MAX_COLLISIONS = 3;
const MAX_PEOPLE = 4;
const MAX_PLANS = 2;

const RANGE_LABEL: Record<RecapRange, string> = { hour: 'Last hour', today: 'Today' };

const FOR_YOU_DOT: Record<RecapForYou['kind'], RecapDot> = {
  block: 'is-block',
  conflict: 'is-warn',
  warn: 'is-warn',
  change: 'is-warn',
  elsewhere: 'is-idle',
  plan: 'is-wait',
  task: 'is-live',
};

const TASK_DOT: Record<RecapTaskKind, RecapDot> = {
  finished: 'is-live',
  landed: 'is-live',
  started: 'is-wait',
  added: 'is-wait',
  cancelled: 'is-idle',
};

function sinceLabel({ from, to }: AwayWindow): string {
  const start = new Date(from * 1000);
  const sameDay = start.toDateString() === new Date(to * 1000).toDateString();
  const time = start.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  // A weekday is ambiguous once it is a week ago.
  const date: Intl.DateTimeFormatOptions =
    to - from < 6 * 86400 ? { weekday: 'short' } : { month: 'short', day: 'numeric' };
  const day = sameDay ? '' : `${start.toLocaleDateString([], date)} `;
  return `since ${day}${time} · ${formatDuration(Math.round(to - from))}`;
}

/** The first `max` lines, and a button for the rest. */
function Lines<T>({ items, max, of, children }: { items: T[]; max: number; of: string; children: (item: T) => ReactNode }) {
  const [all, setAll] = useState(false);
  const rest = items.length - max;
  return (
    <>
      {(all ? items : items.slice(0, max)).map(children)}
      {rest > 0 ? (
        <li>
          <span className="v3-dot is-idle" />
          <button type="button" className="v3-recap__more" aria-expanded={all} onClick={() => setAll(!all)}>
            {all ? 'Show fewer' : `${rest} more ${rest === 1 ? of : `${of}s`}`}
          </button>
        </li>
      ) : null}
    </>
  );
}

function RangePicker({ model }: { model: V3Model }) {
  const { recap, actions } = model;
  return (
    <div className="v3-seg" role="group" aria-label="Time to recap">
      {recap.hasAway ? (
        <button type="button" aria-pressed={recap.range == null} onClick={() => actions.pickRecap(null)}>
          While away
        </button>
      ) : null}
      {(Object.keys(RANGE_LABEL) as RecapRange[]).map((range) => (
        <button
          key={range}
          type="button"
          aria-pressed={recap.range === range}
          onClick={() => actions.pickRecap(range)}
        >
          {RANGE_LABEL[range]}
        </button>
      ))}
    </div>
  );
}

/**
 * What the room did while this tab was in the background or closed, or in a
 * stretch of time picked here (dashboard/recap.ts): what touches your own work
 * first, once it knows who you are, then what got done, what collided, and who
 * did what. An absence's recap stays until dismissed or replaced by the next
 * one. With nothing to show it is one line that offers the ranges.
 */
export default function RecapCard({ model }: { model: V3Model }) {
  const { recap: view, log, held, conflicts, me, lanes, tasks, laneNow, actions } = model;
  const { window, history, range } = view;
  const unpushed = useMemo(
    () => lanes.filter((lane) => isMine(lane.id, me)).flatMap((lane) => lane.pendingFiles),
    [lanes, me],
  );
  const source = useMemo(() => window && recapSource(window, log, history), [window, log, history]);
  const context = useMemo(
    () => ({ held, conflicts, intents: log.intents, me, unpushed, tasks, nowSeconds: laneNow }),
    [held, conflicts, log, me, unpushed, tasks, laneNow],
  );
  const recap = useMemo(
    () => (window && source ? buildRecap(source.log, { ...window, partial: source.partial }, context) : null),
    [window, source, context],
  );

  if (!window || (!recap && !range)) {
    return (
      <section className="v3-section v3-recap__idle" aria-label="Recap">
        <span className="v3-label">Catch up on</span>
        <RangePicker model={model} />
      </section>
    );
  }
  const head = (
    <>
      <div className="v3-section__head">
        <p className="v3-title" id="recap-title">
          {range ? RANGE_LABEL[range] : 'While you were away'}{' '}
          <span className="v3-label v3-recap__since">{sinceLabel(window)}</span>
        </p>
        <button
          type="button"
          className="v3-btn v3-btn--ghost v3-btn--sm"
          onClick={actions.dismissRecap}
          aria-label="Dismiss recap"
        >
          <Icon name="close" size={14} />
        </button>
      </div>
      <RangePicker model={model} />
    </>
  );
  if (!source || !recap) {
    return (
      <section className="v3-section" aria-labelledby="recap-title" data-testid="away-recap">
        {head}
        <p className="v3-recap__summary" role="status">
          {source ? 'Nothing happened in that time.' : 'Loading the room’s history…'}
        </p>
      </section>
    );
  }

  const { forYou, collisions, people, plans } = recap;
  const line = { log: source.log, nowSeconds: model.nowSeconds };
  const copyStandup = () => {
    const everyones = buildRecap(source.log, { ...window, partial: source.partial }, { ...context, me: '' });
    if (everyones) actions.copyText('Standup', recapText(everyones, `What our agents did ${sinceLabel(window)}`));
  };
  return (
    <section className="v3-section" aria-labelledby="recap-title" data-testid="away-recap">
      {head}
      <p className="v3-recap__summary">{recapSummary(recap)}</p>
      {/* Another stretch of time starts with its lists closed again. */}
      <div key={window.from}>
        {forYou ? (
          <div className="v3-recap__you" data-testid="recap-for-you">
            <p className="v3-label">Affects you</p>
            {forYou.length === 0 ? (
              <p className="v3-recap__none">Nothing here touched your work.</p>
            ) : (
              <ul className="v3-feed">
                <Lines items={forYou} max={MAX_FOR_YOU} of="update">
                  {(item) => (
                    <RecapLine
                      key={item.key}
                      {...line}
                      dot={FOR_YOU_DOT[item.kind]}
                      text={item.text}
                      still={item.still}
                      timestamp={item.timestamp}
                      detail={item.detail}
                    />
                  )}
                </Lines>
              </ul>
            )}
          </div>
        ) : null}
        {forYou && recap.tasks.length + collisions.length + people.length + plans.length > 0 ? (
          <p className="v3-label">Everyone</p>
        ) : null}
        <ul className="v3-feed">
          <Lines items={recap.tasks} max={MAX_TASKS} of="task">
            {(t) => (
              <RecapLine
                key={`task|${t.task.task_id}`}
                {...line}
                dot={TASK_DOT[t.kind]}
                text={taskText(t, me)}
                still={landingText(t)}
                note={t.kind === 'finished' ? oneLine(taskResult(t.task)) : null}
                timestamp={t.at}
                detail={taskDetail(t, source.log)}
              />
            )}
          </Lines>
          <Lines items={collisions} max={MAX_COLLISIONS} of="collision">
            {(c) => (
              <RecapLine
                key={c.key}
                {...line}
                dot={c.kind === 'block' ? 'is-block' : 'is-warn'}
                text={collisionText(c)}
                still={stillText(c)}
                timestamp={c.timestamp}
                detail={collisionDetail(c)}
              />
            )}
          </Lines>
          <Lines items={people} max={MAX_PEOPLE} of="agent">
            {(p) => (
              <RecapLine
                key={`person|${p.user_id}`}
                {...line}
                dot="is-live"
                text={personText(p, me)}
                note={p.intent}
                detail={{ users: [p.user_id], files: p.files, until: window.to }}
              />
            )}
          </Lines>
          <Lines items={plans} max={MAX_PLANS} of="plan">
            {(p) => (
              <RecapLine
                key={`plan|${p.user_id}`}
                {...line}
                dot="is-wait"
                text={planText(p)}
                note={p.summary}
                detail={{ users: [p.user_id], files: p.files, until: window.to }}
              />
            )}
          </Lines>
        </ul>
      </div>
      {recap.partial ? (
        <p className="v3-label v3-faint v3-recap__partial">
          This may be incomplete: not everything from that time could be loaded.
        </p>
      ) : null}
      <div className="v3-actions v3-recap__actions">
        {collisions.some((c) => c.active) || forYou?.some((item) => item.active) ? (
          <button
            type="button"
            className="v3-btn v3-btn--secondary v3-btn--sm"
            onClick={() => actions.navigate('conflicts')}
          >
            Review conflicts
          </button>
        ) : null}
        <button type="button" className="v3-btn v3-btn--secondary v3-btn--sm" onClick={copyStandup}>
          <Icon name="copy" size={13} /> Copy as standup
        </button>
        <button type="button" className="v3-btn v3-btn--ghost v3-btn--sm" onClick={() => actions.navigate('timeline')}>
          Timeline <Icon name="arrow" size={13} />
        </button>
        {me ? null : (
          <label className="v3-label v3-recap__who">
            See what affects you: <MePicker model={model} also={people.map((p) => p.user_id)} />
          </label>
        )}
      </div>
    </section>
  );
}
