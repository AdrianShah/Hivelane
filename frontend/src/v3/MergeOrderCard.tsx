import { mergeRows, orderedPlans } from '../dashboard/mergeOrder.ts';
import type { V3Model } from './model';

/**
 * The relay's suggested landing order for the room's unpushed work
 * (server/merge_order.py): who should land first so the others rebase with
 * the least to resolve, and why. Shown only when at least two people's
 * pending work overlaps. In an e2e room without the key, paths and branches
 * read as placeholders; the order is the same.
 */
export default function MergeOrderCard({ model }: { model: V3Model }) {
  const plans = orderedPlans(model.mergeOrder);
  if (plans.length === 0) return null;
  return (
    <section className="v3-section" aria-labelledby="merge-order-title">
      <div className="v3-section__head">
        <p className="v3-title" id="merge-order-title">
          Merge order
        </p>
        <button type="button" className="v3-btn v3-btn--ghost v3-btn--sm" onClick={model.actions.refreshMergeOrder}>
          Refresh
        </button>
      </div>
      {plans.map((plan, index) => (
        <div key={plan.repo_id || index} className="v3-merge-order">
          <p className="v3-label m-0">{plan.summary}</p>
          <ol className="v3-feed">
            {mergeRows(plan).map((row) => (
              <li key={row.userId}>
                <span className={`v3-dot ${row.place === null ? 'is-idle' : row.place === 1 ? 'is-live' : 'is-wait'}`} />
                <div>
                  <span>
                    <strong>{row.place === null ? 'Any time' : `${row.place}.`}</strong> {row.userId}
                    {row.branch ? <span className="v3-mono v3-faint"> {row.branch}</span> : null}
                    {row.online ? '' : ' (offline)'}
                  </span>
                  <time>{row.reason}</time>
                </div>
              </li>
            ))}
          </ol>
          {plan.exact === false ? <p className="v3-label v3-faint m-0">A large group: ordered greedily.</p> : null}
        </div>
      ))}
    </section>
  );
}
