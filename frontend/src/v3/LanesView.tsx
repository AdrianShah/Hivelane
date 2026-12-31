import type { ReactNode } from 'react';
import Lane from '../components/Lane';
import type { Lanes } from '../dashboard/liveLanes';
import type { LaneViews } from '../dashboard/useLaneViews';
import type { V3Model } from './model';
import SetupGuide from './SetupGuide';
import { PageHead } from './Views';

interface Props {
  model: V3Model;
  users: Lanes;
  views: LaneViews;
  filterBar: ReactNode;
}

/** The lanes view (?view=agents): one card per agent, or how to connect the first. */
export default function LanesView({ model, users, views, filterBar }: Props) {
  const { lanes, onlineIds, highlightFile, feedback, votes, laneNow, roomId, settings, actions } = model;
  const { visibleLaneIds, conflictedUsers, laneDerived, laneFileFilter, tasksByClaimer } = views;
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main">
        <PageHead
          title={
            lanes.length
              ? `${onlineIds.length} of ${lanes.length} ${lanes.length === 1 ? 'lane' : 'lanes'} live.`
              : 'No lanes yet.'
          }
          sub="One lane per agent: status, current intent, plan checklist and latest diffs, live."
        />
        {lanes.length ? (
          <section className="v3-section">
            {filterBar}
            {visibleLaneIds.length === 0 ? (
              <div className="v3-empty">
                <p className="v3-title">No lanes match these filters</p>
                <p className="v3-label">Clear a filter or widen the search to see everyone again.</p>
              </div>
            ) : (
              <div className="lane-grid">
                {visibleLaneIds.map((id, index) => (
                  <Lane
                    key={id}
                    userId={id}
                    state={users[id]}
                    inConflict={conflictedUsers.has(id)}
                    highlightFile={highlightFile}
                    index={index}
                    offlineSince={users[id].offlineSince}
                    plan={users[id].plan}
                    branch={users[id].branch}
                    feedback={feedback}
                    votes={votes}
                    onVote={actions.vote}
                    status={laneDerived[id].status}
                    recentEdits={laneDerived[id].recentEdits}
                    editedPlanFiles={laneDerived[id].editedPlanFiles}
                    lastActivity={laneDerived[id].lastActivity}
                    nowSeconds={laneNow}
                    fileFilter={laneFileFilter}
                    claimedTasks={tasksByClaimer[id]}
                  />
                ))}
              </div>
            )}
          </section>
        ) : (
          <SetupGuide
            roomId={roomId}
            connected={model.status === 'connected'}
            anyAgent={false}
            e2e={settings?.e2e ?? false}
            actions={actions}
            shareUrl={model.shareUrl}
          />
        )}
      </div>
    </div>
  );
}
