import { useMemo } from 'react';
import { fileMatches, matchesLane, type DashboardFilters } from './filters';
import { mainNames } from './identity';
import { deriveLane } from './laneFacts';
import { buildLaneViews, claimedTasks, usersInConflict } from './laneViews';
import type { RoomState } from './roomReducer';
import type { SessionLog } from './sessionLog';

interface Options {
  room: RoomState;
  log: SessionLog;
  filters: DashboardFilters;
  /** "now" in coarse steps: a finer one would derive every lane on every render. */
  laneNow: number;
}

/**
 * Everything the views show per lane: status and history from the session log,
 * then filters (shared with the timeline and heat map, kept in the URL).
 * Recomputed when the log, the lanes or the coarse clock move.
 */
export function useLaneViews({ room, log, filters, laneNow }: Options) {
  const { users, conflicts, tasks, releasedAt, queuedAt } = room;
  const displayUserIds = useMemo(() => Object.keys(users), [users]);
  // Offline lanes stay on the board but are not "agents" in any count.
  const onlineUserIds = useMemo(
    () => displayUserIds.filter((id) => users[id].offlineSince == null),
    [displayUserIds, users],
  );
  const conflictedUsers = useMemo(() => usersInConflict(conflicts), [conflicts]);
  const totalDiffs = useMemo(() => Object.values(users).reduce((sum, u) => sum + u.changes.length, 0), [users]);
  const tasksByClaimer = useMemo(() => claimedTasks(tasks), [tasks]);
  // Who a dashboard's task can be suggested for: each person's main name
  // (agent lanes are "<person>-<agent>").
  const taskPeople = useMemo(() => mainNames(Object.keys(users)), [users]);
  const laneDerived = useMemo(
    () => Object.fromEntries(displayUserIds.map((id) => [id, deriveLane(log, id, users[id], laneNow)])),
    [log, users, displayUserIds, laneNow],
  );
  const visibleLaneIds = useMemo(
    () => displayUserIds.filter((id) => matchesLane(laneDerived[id].facts, filters)),
    [displayUserIds, laneDerived, filters],
  );
  const fileFilterText = filters.file;
  const laneFileFilter = useMemo(
    () => (fileFilterText.trim() ? (path: string) => fileMatches(fileFilterText, path) : undefined),
    [fileFilterText],
  );
  // v3 lane views and the edits Hivelane is holding.
  const { lanes, held } = useMemo(
    () =>
      buildLaneViews({
        userIds: displayUserIds,
        users,
        log,
        laneDerived,
        releasedAt,
        queuedAt,
        conflictedUsers,
        tasks,
        tasksByClaimer,
        nowSeconds: laneNow,
      }),
    [log, displayUserIds, users, laneDerived, releasedAt, queuedAt, conflictedUsers, laneNow, tasksByClaimer, tasks],
  );
  return {
    displayUserIds,
    onlineUserIds,
    conflictedUsers,
    totalDiffs,
    tasksByClaimer,
    taskPeople,
    laneDerived,
    visibleLaneIds,
    laneFileFilter,
    lanes,
    held,
  };
}

export type LaneViews = ReturnType<typeof useLaneViews>;
