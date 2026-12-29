import { useId, useMemo, useState } from 'react';
import Icon from '../components/Icon';
import { baseName, plural } from '../dashboard/headline';
import {
  clashText,
  findHotspots,
  outcomeText,
  pairsText,
  type Hotspot,
} from '../dashboard/hotspots';
import { clockTime, relativeTime } from '../dashboard/people';
import { rangeWindow, type RecapRange } from '../dashboard/recap';
import type { V3Model } from './model';

const MAX_SPOTS = 5;
/** Shown before asking for the rest: each takes several lines. */
const FIRST_SPOTS = 3;
/** Clashes listed under one file. */
const MAX_CLASHES = 8;

const RANGE_LABEL: Record<RecapRange, string> = { hour: 'Last hour', today: 'Today' };
const RANGE_TEXT: Record<RecapRange, string> = { hour: 'in the last hour', today: 'today' };

function Spot({ spot, nowSeconds }: { spot: Hotspot; nowSeconds: number }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const { file, clashes, symbols, suggestion } = spot;
  const rest = clashes.length - MAX_CLASHES;
  return (
    <li>
      <span className={`v3-dot ${spot.held > 0 ? 'is-block' : 'is-warn'}`} />
      <div>
        <button
          type="button"
          className="v3-recap__line"
          aria-expanded={open}
          aria-controls={open ? id : undefined}
          onClick={() => setOpen(!open)}
        >
          <span>
            <strong title={file}>{baseName(file)}</strong> · {plural(clashes.length, 'collision')}
            <span className="v3-recap__note">
              {outcomeText(spot)} · {pairsText(spot)}
            </span>
            {symbols.length > 0 ? (
              <span className="v3-recap__note">
                Mostly around <code>{symbols[0]}</code>
                {symbols[1] ? (
                  <>
                    {' '}
                    and <code>{symbols[1]}</code>
                  </>
                ) : null}
              </span>
            ) : null}
          </span>
          <Icon name="chevron" size={14} />
        </button>
        {suggestion ? <p className="v3-hotspot__tip">{suggestion}</p> : null}
        {open ? (
          <div id={id} className="v3-recap__detail">
            <code>{file}</code>
            <ul className="v3-hotspot__clashes">
              {clashes.slice(0, MAX_CLASHES).map((clash) => (
                <li key={clash.key}>
                  <span>{clashText(clash)}</span>
                  {clash.reason ? <span className="v3-recap__note">{clash.reason}</span> : null}
                  <time>
                    {clockTime(clash.to)} · {relativeTime(clash.to, nowSeconds)}
                  </time>
                </li>
              ))}
            </ul>
            {rest > 0 ? <p className="v3-faint">and {rest} earlier</p> : null}
          </div>
        ) : null}
      </div>
    </li>
  );
}

/**
 * The files where agents keep colliding (dashboard/hotspots.ts), worst first,
 * with what would stop it when that is clear. Opens onto each file's clashes.
 */
export default function HotspotsCard({ model }: { model: V3Model }) {
  const { hotspots: view, laneNow, nowSeconds, actions } = model;
  const { range, logs, since, canLoad, loading } = view;
  const { from } = rangeWindow(range, laneNow, laneNow);
  // laneNow moves in steps; what arrived since the last one counts already.
  const spots = useMemo(() => findHotspots(logs, from, Number.POSITIVE_INFINITY), [logs, from]);
  const missing = since > from;
  const [all, setAll] = useState(false);
  const top = spots.slice(0, MAX_SPOTS);
  return (
    <section className="v3-section" aria-labelledby="hotspots-title" data-testid="hotspots">
      <div className="v3-section__head">
        <p className="v3-title" id="hotspots-title">
          Conflict hotspots
        </p>
        <div className="v3-seg" role="group" aria-label="Time to count collisions in">
          {(Object.keys(RANGE_LABEL) as RecapRange[]).map((key) => (
            <button key={key} type="button" aria-pressed={range === key} onClick={() => actions.pickHotspots(key)}>
              {RANGE_LABEL[key]}
            </button>
          ))}
        </div>
      </div>
      {spots.length === 0 ? (
        <p className="v3-recap__none">No file had more than one collision {RANGE_TEXT[range]}.</p>
      ) : (
        <ul className="v3-feed">
          {(all ? top : top.slice(0, FIRST_SPOTS)).map((spot) => (
            <Spot key={spot.file} spot={spot} nowSeconds={nowSeconds} />
          ))}
          {top.length > FIRST_SPOTS ? (
            <li>
              <span className="v3-dot is-idle" />
              <button type="button" className="v3-recap__more" aria-expanded={all} onClick={() => setAll(!all)}>
                {all ? 'Show fewer' : plural(top.length - FIRST_SPOTS, 'more file')}
              </button>
            </li>
          ) : null}
        </ul>
      )}
      {all && spots.length > MAX_SPOTS ? (
        <p className="v3-label v3-faint">and {plural(spots.length - MAX_SPOTS, 'other file')} with fewer</p>
      ) : null}
      <div role="status">
        {loading ? (
          <p className="v3-label v3-faint">Loading the room’s history…</p>
        ) : missing ? (
          <p className="v3-label v3-faint">
            Collisions from before {clockTime(since)} may be missing.{' '}
            {canLoad ? (
              <button type="button" className="v3-recap__more" onClick={() => actions.pickHotspots(range)}>
                Load them
              </button>
            ) : null}
          </p>
        ) : null}
      </div>
    </section>
  );
}
