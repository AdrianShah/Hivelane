import { Mascot } from '../brand/BrandArt';
import Bee from '../components/Bee';
import DiffLines from '../components/DiffLines';
import Icon from '../components/Icon';
import type { LineRange } from '../dashboard/charts';
import { conflictKey } from '../dashboard/laneReducer';
import { LANE_STATE_LABEL } from '../dashboard/laneState';
import { agentLabel, relativeTime } from '../dashboard/people';
import { diffFor } from '../dashboard/sessionLog';
import type { ConflictAlert } from '../types';
import { OverlapBar } from './Charts';
import PageHead from './PageHead';
import type { HeldEdit, LaneView, V3Model } from './model';

interface Dispute {
  key: string;
  file_path: string;
  users: string[];
  timestamp: number;
  verdict: string;
  explanation: string;
  held: HeldEdit | null;
  alert: ConflictAlert | null;
}

function disputes(model: V3Model): Dispute[] {
  const out = new Map<string, Dispute>();
  for (const held of model.held) {
    const users = [held.user_id, ...held.others.filter((u) => u !== held.user_id)];
    out.set(held.file_path, {
      key: `held:${held.decision_id}`,
      file_path: held.file_path,
      users,
      timestamp: held.timestamp,
      verdict: 'held',
      explanation: held.reason,
      held,
      alert: null,
    });
  }
  for (const alert of model.conflicts) {
    const existing = out.get(alert.file_path);
    if (existing) {
      existing.alert = alert;
      continue;
    }
    out.set(alert.file_path, {
      key: conflictKey(alert),
      file_path: alert.file_path,
      users: alert.users,
      timestamp: alert.timestamp,
      verdict: alert.verdict,
      explanation: alert.explanation,
      held: null,
      alert,
    });
  }
  return [...out.values()].sort((a, b) => (b.held ? 1 : 0) - (a.held ? 1 : 0) || b.timestamp - a.timestamp);
}

function Side({ model, lane, user, file, at }: { model: V3Model; lane: LaneView | undefined; user: string; file: string; at: number }) {
  const touch = diffFor(model.log, user, file, at);
  return (
    <div className="v3-side">
      <div className="flex items-center gap-3">
        <Bee state={lane?.state ?? 'offline'} accent={lane?.color ?? 'var(--v3-idle)'} size={30} />
        <div className="min-w-0">
          <p className="m-0 text-[13.5px] font-medium truncate">{user}</p>
          <p className="m-0 v3-label">
            {lane ? `${agentLabel(lane.agent)} · ${LANE_STATE_LABEL[lane.state]}` : 'left the room'}
          </p>
        </div>
      </div>
      <p className="m-0 text-[13px] leading-relaxed">
        {touch?.intent ?? lane?.intent ?? <span className="v3-faint">No intent shared.</span>}
      </p>
      {touch ? (
        <div className="diff-shell">
          <DiffLines diff={touch.diff} maxHeight="max-h-72" />
        </div>
      ) : (
        <p className="m-0 v3-label v3-faint">No diff yet: the check came before the edit.</p>
      )}
    </div>
  );
}

/** Conflicts: both sides of each contested file, and the actions that settle it. */
export default function ConflictsView({ model }: { model: V3Model }) {
  const { actions } = model;
  const list = disputes(model);
  const lanes = Object.fromEntries(model.lanes.map((l) => [l.id, l]));
  if (list.length === 0) {
    return (
      <div className="v3-grid v3-grid--single">
        <div className="v3-main v3-enter">
          <section className="v3-empty">
            <Mascot pose="clear" size={96} />
            <h1 className="v3-headline" style={{ textAlign: 'center' }}>
              All clear.
            </h1>
            <p className="v3-sub" style={{ textAlign: 'center' }}>
              Nobody is in anyone else&apos;s file. Overlaps and held edits show up here, side by side, with what to do
              about them.
            </p>
            <button type="button" className="v3-btn v3-btn--secondary" onClick={() => actions.navigate('history')}>
              <Icon name="history" size={15} /> Conflict history
            </button>
          </section>
        </div>
      </div>
    );
  }
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main v3-enter">
        <PageHead
          title={
            <>
              <span className="v3-dot v3-headline__tone is-warn is-pulse" aria-hidden="true" />
              {list.length === 1 ? 'One file needs a decision.' : `${list.length} files need a decision.`}
            </>
          }
          sub={
            model.isOwner
              ? 'Release a hold, pick who goes first, or ping an agent. The relay applies it at once and tells the agents.'
              : 'Only the room owner can resolve these (the browser that created the room). You can still see both sides.'
          }
        />
        {list.map((d) => {
          const [a, b] = d.users;
          // The edit each side made to this file (the session log keeps it
          // even after the lane has moved on to another file).
          const ranges = (user: string) =>
            ((diffFor(model.log, user, d.file_path, d.timestamp)?.line_ranges ??
              lanes[user]?.changes.find((c) => c.file_path === d.file_path)?.line_ranges ??
              []) as LineRange[]);
          return (
            <section key={d.key} className="v3-section v3-conflict" aria-label={`Conflict on ${d.file_path}`}>
              <div className="v3-section__head">
                <div className="min-w-0">
                  <p className="v3-title v3-mono truncate">{d.file_path}</p>
                  <p className="v3-label" style={{ marginTop: 4 }}>
                    <span className={`v3-dot ${d.held ? 'is-block' : 'is-warn'}`} aria-hidden="true" />{' '}
                    {d.held
                      ? `${d.held.user_id}'s edit is held${d.held.queue_position ? ` (#${d.held.queue_position} in line)` : ''}`
                      : d.verdict === 'overlapping'
                        ? 'Overlapping edits'
                        : 'Related edits'}{' '}
                    · {relativeTime(d.timestamp, model.nowSeconds)}
                  </p>
                </div>
                {d.alert ? (
                  <button type="button" className="v3-icon-btn" aria-label="Hide this alert" onClick={() => actions.dismissConflict(d.alert!)}>
                    <Icon name="close" size={15} />
                  </button>
                ) : null}
              </div>
              {d.explanation ? <p className="v3-sub" style={{ marginTop: -4, marginBottom: 14 }}>{d.explanation}</p> : null}
              <div className="v3-sides">
                {a ? <Side model={model} lane={lanes[a]} user={a} file={d.file_path} at={d.timestamp} /> : null}
                {b ? <Side model={model} lane={lanes[b]} user={b} file={d.file_path} at={d.timestamp} /> : null}
              </div>
              {a && b ? (
                <div style={{ marginTop: 14 }}>
                  <OverlapBar mine={ranges(a)} theirs={ranges(b)} mineLabel={a} theirsLabel={b} />
                </div>
              ) : null}
              <div className="v3-actions" style={{ marginTop: 16 }}>
                {d.held ? (
                  <button
                    type="button"
                    className="v3-btn v3-btn--primary"
                    disabled={!model.isOwner}
                    onClick={() => actions.releaseHold(d.held!)}
                  >
                    <Icon name="release" size={15} /> Release {d.held.user_id}&apos;s hold
                  </button>
                ) : null}
                {d.users.slice(0, 2).map((user) => (
                  <button
                    key={user}
                    type="button"
                    className="v3-btn v3-btn--secondary"
                    disabled={!model.isOwner || !model.onlineIds.includes(user)}
                    onClick={() => actions.goFirst(d.file_path, user)}
                  >
                    <Icon name="first" size={15} /> {user} goes first
                  </button>
                ))}
                {d.users.slice(0, 2).map((user) => (
                  <button
                    key={`ping-${user}`}
                    type="button"
                    className="v3-btn v3-btn--ghost"
                    disabled={!model.isOwner || !model.onlineIds.includes(user)}
                    onClick={() => actions.ping(user, `${d.file_path} is contested; check the Hivelane dashboard`)}
                  >
                    <Icon name="ping" size={15} /> Ping {user}
                  </button>
                ))}
              </div>
            </section>
          );
        })}
      </div>
    </div>
  );
}
