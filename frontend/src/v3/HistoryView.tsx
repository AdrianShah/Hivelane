import Icon from '../components/Icon';
import { clockTime } from '../dashboard/people';
import PageHead from './PageHead';
import type { V3Model } from './model';

/** History: the collisions this dashboard has seen since it opened. */
export default function HistoryView({ model }: { model: V3Model }) {
  const rows = model.log.timeline;
  const hours = model.settings?.history_hours ?? 0;
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main v3-enter">
        <PageHead
          title={rows.length ? `${rows.length} collisions this session.` : 'No collisions this session.'}
          sub={
            hours > 0
              ? `The relay keeps ${hours} h of history for this room: Replay plays it back.`
              : 'This list covers what this dashboard saw since it opened. The relay keeps no history for this room.'
          }
        >
          {hours > 0 ? (
            <button type="button" className="v3-btn v3-btn--secondary" onClick={() => model.actions.navigate('replay')}>
              <Icon name="replay" size={15} /> Open replay
            </button>
          ) : null}
        </PageHead>
        {rows.length ? (
          <section className="v3-section" style={{ overflowX: 'auto' }}>
            <table className="v3-table" style={{ minWidth: 560 }}>
              <thead>
                <tr>
                  <th>When</th>
                  <th>What</th>
                  <th>Who</th>
                  <th>File</th>
                  <th>Outcome</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((entry) => (
                  <tr key={entry.key}>
                    <td className="v3-mono v3-muted" style={{ fontSize: 12 }}>
                      {clockTime(entry.timestamp)}
                    </td>
                    <td>
                      <span className="inline-flex items-center gap-2">
                        <span className={`v3-dot ${entry.kind === 'block' ? 'is-block' : 'is-warn'}`} aria-hidden="true" />
                        {entry.kind === 'block' ? 'Held' : entry.kind === 'warn' ? 'Warned' : 'Overlap'}
                        {entry.repeats > 1 ? <span className="v3-faint">×{entry.repeats}</span> : null}
                      </span>
                    </td>
                    <td>{entry.users.join(' · ')}</td>
                    <td className="v3-mono" style={{ fontSize: 12 }}>
                      {entry.file_path}
                    </td>
                    <td className="v3-muted">{model.prevention.outcomes[entry.key] ?? (entry.kind === 'conflict' ? '' : 'unknown')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        ) : null}
      </div>
    </div>
  );
}
