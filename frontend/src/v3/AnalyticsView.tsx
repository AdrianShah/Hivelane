import DetectionQuality from '../components/DetectionQuality';
import OutcomeLedger from '../components/OutcomeLedger';
import type { LedgerTotals } from '../dashboard/ledger';
import { formatDuration } from '../dashboard/stats';
import { aggregateQuality } from '../detection';
import type { DecisionScope } from '../types';
import PageHead from './PageHead';
import type { V3Model } from './model';

/** Analytics: the session's figures, how the warnings were rated, and what came of them. */
export default function AnalyticsView({
  model,
  scopes,
  ledger,
  e2e = false,
}: {
  model: V3Model;
  scopes: Record<string, DecisionScope>;
  ledger?: LedgerTotals;
  e2e?: boolean;
}) {
  const { stats } = model;
  const figures: [string, string][] = [
    ['Agents online', String(model.onlineIds.length)],
    ['People this session', String(stats.people)],
    ['Edits', String(stats.edits)],
    ['Files touched', String(stats.filesTouched)],
    ['Held edits', String(stats.blocks)],
    ['Warnings', String(stats.warns)],
    ['Overlaps', String(stats.conflicts)],
    ['Prevented', String(stats.prevented)],
  ];
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main v3-enter">
        <PageHead
          title={`${stats.edits} edits across ${stats.filesTouched} files${stats.sessionSeconds ? ` in ${formatDuration(stats.sessionSeconds)}` : ''}.`}
          sub={stats.agentKinds.length ? `Agents seen: ${stats.agentKinds.join(', ')}.` : 'Session metrics for this room.'}
        />
        <div className="v3-stats">
          {figures.map(([label, value]) => (
            <div key={label} className="v3-stat" style={{ cursor: 'default' }}>
              <span className="v3-label">{label}</span>
              <span className="v3-num v3-num--sm">{value}</span>
            </div>
          ))}
        </div>
        <section className="v3-section">
          <DetectionQuality rows={aggregateQuality(scopes, model.feedback)} />
        </section>
        {ledger && (
          <section className="v3-section">
            <OutcomeLedger totals={ledger} e2e={e2e} />
          </section>
        )}
      </div>
    </div>
  );
}
