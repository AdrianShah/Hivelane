import { SCOPE_LABEL } from '../detection';
import { realShare, type LedgerTotals } from '../dashboard/ledger';

/**
 * Collisions prevented, from real outcomes: the room's members' outcome
 * ledgers (docs/outcomes.md), summed. Definitions are spelled out on the
 * card because each number is a judgement, not a measurement.
 */
export default function OutcomeLedger({ totals, e2e }: { totals: LedgerTotals; e2e: boolean }) {
  const share = realShare(totals);
  const figures: [string, number, string][] = [
    ['Warnings', totals.warnings, 'warn decisions the members’ agents received'],
    ['Blocks', totals.blocks, 'held edits'],
    ['Likely prevented', totals.likely_prevented, 'later confirmed real (merge conflict, same code landed, or voted useful) and the agent held off'],
    ['Conflicts anyway', totals.conflicts_anyway, 'confirmed real, but the agent edited the file within 2 minutes'],
    ['False alarms', totals.false_alarms, 'upstream changes landed elsewhere without a conflict, or voted noise'],
    ['Unlabelled', totals.unlabelled, 'no merge, pull or vote yet; counted on neither side'],
  ];
  return (
    <section className="lane-shell rounded-2xl p-5 mb-6" aria-labelledby="ol-title">
      <h2 id="ol-title" className="section-label m-0">
        Collisions prevented (from outcomes)
      </h2>
      <p className="text-[12px] text-on-muted mt-1 mb-4">
        {totals.members === 0
          ? e2e
            ? 'This room is end-to-end encrypted: outcome labels stay on each machine. Run `hivelane stats` locally.'
            : 'No outcome ledgers yet. Daemons share counts (never paths) after their first warning; `share_ledger = false` turns it off.'
          : `${totals.members} member${totals.members === 1 ? '' : 's'} reporting` +
            (share === null ? '; nothing labelled yet.' : `; ${Math.round(share * 100)}% of labelled warnings were real.`) +
            (totals.quieted ? ` ${totals.quieted} warnings quieted by calibration.` : '')}
      </p>
      {totals.members > 0 && (
        <>
          <div className="v3-stats">
            {figures.map(([label, value, meaning]) => (
              <div key={label} className="v3-stat" style={{ cursor: 'default' }} title={meaning}>
                <span className="v3-label">{label}</span>
                <span className="v3-num v3-num--sm">{value}</span>
              </div>
            ))}
          </div>
          {totals.byScope.length > 0 && (
            <table className="w-full text-left border-collapse text-[12.5px] mt-4">
              <thead>
                <tr className="text-[10px] uppercase tracking-[0.12em] text-on-dim">
                  <th className="py-1.5 font-bold">Scope</th>
                  <th className="py-1.5 font-bold text-right">Issued</th>
                  <th className="py-1.5 font-bold text-right">Real</th>
                  <th className="py-1.5 font-bold text-right">False alarms</th>
                </tr>
              </thead>
              <tbody>
                {totals.byScope.map((row) => (
                  <tr key={row.scope} className="border-t border-outline-soft/50">
                    <td className="py-2 text-on-surface">{SCOPE_LABEL[row.scope] ?? row.scope}</td>
                    <td className="py-2 text-right font-mono tabular-nums text-on-muted">{row.issued}</td>
                    <td className="py-2 text-right font-mono tabular-nums text-emerald">{row.conflicts}</td>
                    <td className="py-2 text-right font-mono tabular-nums text-error">{row.false_alarms}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </>
      )}
    </section>
  );
}
