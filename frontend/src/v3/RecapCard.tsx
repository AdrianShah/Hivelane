import { useMemo } from 'react';
import Icon from '../components/Icon';
import {
  buildRecap,
  collisionDetail,
  collisionText,
  personText,
  planText,
  recapSource,
  recapSummary,
  recapText,
  stillText,
  type AwayWindow,
} from '../dashboard/recap';
import { isMine } from '../dashboard/identity';
import { formatDuration } from '../dashboard/stats';
import MePicker from './MePicker';
import RecapLine from './RecapLine';
import type { V3Model } from './model';

/** Lines shown per group; the timeline and the feed have the rest. */
const MAX_FOR_YOU = 5;
const MAX_COLLISIONS = 3;
const MAX_PEOPLE = 4;
const MAX_PLANS = 2;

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
 * What the room did while this tab was in the background or closed
 * (dashboard/recap.ts): what touches your own work first, once it knows who
 * you are, then what still needs someone, then who did what.
 * Stays until dismissed or replaced by the next absence; not shown when
 * nothing happened, or when a closed tab's room keeps no history.
 */
export default function RecapCard({ model }: { model: V3Model }) {
  const { away, awayHistory, log, held, conflicts, me, lanes, laneNow, actions } = model;
  const unpushed = useMemo(
    () => lanes.filter((lane) => isMine(lane.id, me)).flatMap((lane) => lane.pendingFiles.map((file) => file.path)),
    [lanes, me],
  );
  const source = useMemo(() => away && recapSource(away, log, awayHistory), [away, log, awayHistory]);
  const context = useMemo(
    () => ({ held, conflicts, intents: log.intents, me, unpushed, nowSeconds: laneNow }),
    [held, conflicts, log, me, unpushed, laneNow],
  );
  const recap = useMemo(
    () => (away && source ? buildRecap(source.log, { ...away, partial: source.partial }, context) : null),
    [away, source, context],
  );
  if (!away || !source || !recap) return null;
  const line = { log: source.log, nowSeconds: model.nowSeconds };
  const copyStandup = () => {
    const everyones = buildRecap(source.log, { ...away, partial: source.partial }, { ...context, me: '' });
    if (everyones) actions.copyText('Standup', recapText(everyones, `What our agents did ${sinceLabel(away)}`));
  };
  const { forYou, collisions, people, plans } = recap;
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
      {forYou ? (
        <div className="v3-recap__you" data-testid="recap-for-you">
          <p className="v3-label">Affects you</p>
          {forYou.length === 0 ? (
            <p className="v3-recap__none">Nothing here touched your work.</p>
          ) : (
            <ul className="v3-feed">
              {forYou.slice(0, MAX_FOR_YOU).map((item) => (
                <RecapLine
                  key={item.key}
                  {...line}
                  dot={item.kind === 'block' ? 'is-block' : item.kind === 'plan' ? 'is-wait' : 'is-warn'}
                  text={item.text}
                  still={item.still}
                  timestamp={item.timestamp}
                  detail={item.detail}
                />
              ))}
              <More count={forYou.length - MAX_FOR_YOU} of="update" />
            </ul>
          )}
        </div>
      ) : null}
      {forYou && collisions.length + people.length + plans.length > 0 ? <p className="v3-label">Everyone</p> : null}
      <ul className="v3-feed">
        {collisions.slice(0, MAX_COLLISIONS).map((c) => (
          <RecapLine
            key={c.key}
            {...line}
            dot={c.kind === 'block' ? 'is-block' : 'is-warn'}
            text={collisionText(c)}
            still={stillText(c)}
            timestamp={c.timestamp}
            detail={collisionDetail(c)}
          />
        ))}
        <More count={collisions.length - MAX_COLLISIONS} of="collision" />
        {people.slice(0, MAX_PEOPLE).map((p) => (
          <RecapLine
            key={`person|${p.user_id}`}
            {...line}
            dot="is-live"
            text={personText(p, me)}
            note={p.intent}
            detail={{ users: [p.user_id], files: p.files, until: away.to }}
          />
        ))}
        <More count={people.length - MAX_PEOPLE} of="agent" />
        {plans.slice(0, MAX_PLANS).map((p) => (
          <RecapLine
            key={`plan|${p.user_id}`}
            {...line}
            dot="is-wait"
            text={planText(p)}
            note={p.summary}
            detail={{ users: [p.user_id], files: p.files, until: away.to }}
          />
        ))}
        <More count={plans.length - MAX_PLANS} of="plan" />
      </ul>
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
