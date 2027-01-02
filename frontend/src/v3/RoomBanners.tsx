import E2EBanner from '../components/E2EBanner';
import JoinRequestsBanner from '../components/JoinRequestsBanner';
import type { AccessState } from '../dashboard/accessReducer';
import type { V3Model } from './model';
import { PlanStrip } from './PlanControls';

interface Props {
  model: V3Model;
  admission: AccessState;
  /** This browser holds the room's passphrase. */
  hasKey: boolean;
  onKey: (key: string) => void;
  onForgetKey: () => void;
  onDecideJoin: (requestId: string, approve: boolean) => void;
  creatingRoom: boolean;
}

/**
 * What has to be dealt with before the view below makes sense: a missing room
 * key, people waiting to come in, not being let in, a room that is gone, and a
 * plan nobody works on.
 */
export default function RoomBanners({
  model,
  admission: { status, isOwner, accessNotice, joinRequests, e2eState },
  hasKey,
  onKey,
  onForgetKey,
  onDecideJoin,
  creatingRoom,
}: Props) {
  const { roomId, settings, plan, view, actions } = model;
  return (
    <>
      {settings?.e2e || e2eState !== 'off' ? (
        <E2EBanner state={e2eState} hasKey={hasKey} onKey={onKey} onForget={onForgetKey} />
      ) : null}
      {isOwner ? <JoinRequestsBanner requests={joinRequests} onDecide={onDecideJoin} /> : null}
      {status === 'pending' || status === 'refused' || status === 'room_missing' ? (
        <section className="v3-section" role="status" aria-live="polite" style={{ borderBottom: '1px solid var(--v3-hairline)' }}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="m-0 text-[13.5px] flex items-center gap-2.5">
              <span className={`v3-dot ${status === 'pending' ? 'is-wait is-pulse' : 'is-block'}`} aria-hidden="true" />
              {status === 'pending'
                ? (accessNotice ?? "This room requires an owner's approval. Waiting for an owner to let this dashboard in…")
                : status === 'refused'
                  ? `This dashboard was not let into room ${roomId}: ${accessNotice ?? 'an owner did not approve it'}.`
                  : `Room ${roomId} is gone on the relay (expired or redeployed). Create a new room, then run hivelane up --room <new code> in each repo.`}
            </p>
            {status === 'refused' ? (
              <button type="button" className="v3-btn v3-btn--primary v3-btn--sm" onClick={actions.retryJoin}>
                Ask again
              </button>
            ) : status === 'room_missing' ? (
              <button type="button" className="v3-btn v3-btn--primary v3-btn--sm" onClick={actions.newRoom} disabled={creatingRoom}>
                {creatingRoom ? 'Creating…' : 'New room'}
              </button>
            ) : null}
          </div>
        </section>
      ) : null}
      <PlanStrip control={plan} view={view} />
    </>
  );
}
