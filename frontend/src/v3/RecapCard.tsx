import { useMemo } from 'react';
import Icon from '../components/Icon';
import {
  buildRecap,
  collisionText,
  personText,
  planText,
  recapSummary,
  type AwayWindow,
} from '../dashboard/recap';
import { relativeTime } from '../dashboard/people';
import { formatDuration } from '../dashboard/stats';
import type { V3Model } from './model';

/** Lines shown per group; the timeline and the feed have the rest. */
const MAX_COLLISIONS = 3;
const MAX_PEOPLE = 4;
const MAX_PLANS = 2;

function sinceLabel({ from, to }: AwayWindow): string {
  const start = new Date(from * 1000);
  const sameDay = start.toDateString() === new Date(to * 1000).toDateString();
  const time = start.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  const day = sameDay ? '' : `${start.toLocaleDateString([], { weekday: 'short' })} `;
  return `since ${day}${time} · ${formatDuration(Math.round(to - from))}`;
}

function More({ count, of }: { count: number; of: string }) {
  if (count <= 0) return null;
  return (
    <li>
      <span className="v3-dot is-idle" />
      <span className="v3-faint">
        {count} more {count === 1 ? of : `${of}s`}
      </span>
    </li>
  );
}

/**
 * What the room did while this tab was in the background (dashboard/recap.ts):
 * what still needs someone first, then who did what. Stays until dismissed or
 * replaced by the next absence; not shown when nothing happened.
 */
export default function RecapCard({ model }: { model: V3Model }) {
  const { away, log, held, conflicts, laneNow, actions } = model;
  const recap = useMemo(
    () => (away ? buildRecap(log, away, { held, conflicts, nowSeconds: laneNow }) : null),
    [away, log, held, conflicts, laneNow],
  );
  if (!away || !recap) return null;
  const { collisions, people, plans } = recap;
  return (
    <section className="v3-section" aria-labelledby="recap-title" data-testid="away-recap">
      <div className="v3-section__head">
        <p className="v3-title" id="recap-title">
          While you were away <span className="v3-label v3-recap__since">{sinceLabel(away)}</span>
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
      <p className="v3-recap__summary">{recapSummary(recap)}</p>
      <ul className="v3-feed">
        {collisions.slice(0, MAX_COLLISIONS).map((c) => (
          <li key={c.key}>
            <span className={`v3-dot ${c.kind === 'block' ? 'is-block' : 'is-warn'}`} />
            <div>
              <span title={c.file_path}>{collisionText(c)}</span>
              {c.active ? <strong> · {c.kind === 'block' ? 'still held' : 'still overlapping'}</strong> : null}
              <time>{relativeTime(c.timestamp, model.nowSeconds)}</time>
            </div>
          </li>
        ))}
        <More count={collisions.length - MAX_COLLISIONS} of="collision" />
        {people.slice(0, MAX_PEOPLE).map((p) => (
          <li key={`person|${p.user_id}`}>
            <span className="v3-dot is-live" />
            <div>
              <span title={p.files.join('\n')}>{personText(p)}</span>
              {p.intent ? <span className="v3-recap__note">{p.intent}</span> : null}
            </div>
          </li>
        ))}
        <More count={people.length - MAX_PEOPLE} of="agent" />
        {plans.slice(0, MAX_PLANS).map((p) => (
          <li key={`plan|${p.user_id}`}>
            <span className="v3-dot is-wait" />
            <div>
              <span title={p.files.join('\n')}>{planText(p)}</span>
              {p.summary ? <span className="v3-recap__note">{p.summary}</span> : null}
            </div>
          </li>
        ))}
        <More count={plans.length - MAX_PLANS} of="plan" />
      </ul>
      {recap.partial ? (
        <p className="v3-label v3-faint v3-recap__partial">
          This may be incomplete: the dashboard lost its connection or ran out of room for part of that time.
        </p>
      ) : null}
      <div className="v3-actions v3-recap__actions">
        {collisions.some((c) => c.active) ? (
          <button
            type="button"
            className="v3-btn v3-btn--secondary v3-btn--sm"
            onClick={() => actions.navigate('conflicts')}
          >
            Review conflicts
          </button>
        ) : null}
        <button type="button" className="v3-btn v3-btn--ghost v3-btn--sm" onClick={() => actions.navigate('timeline')}>
          Timeline <Icon name="arrow" size={13} />
        </button>
      </div>
    </section>
  );
}
