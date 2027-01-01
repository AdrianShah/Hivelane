import { useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import FilterBar from './components/FilterBar';
import HeatMapView from './components/HeatMapView';
import MobileNav from './components/MobileNav';
import NotificationsSettings from './components/NotificationsSettings';
import { ShareCardDialog } from './components/PreventedCounter';
import ReplayView from './components/ReplayView';
import ShortcutHelp from './components/ShortcutHelp';
import Sidebar, { type AppView } from './components/Sidebar';
import TasksView from './components/TasksView';
import TimelineView from './components/TimelineView';
import { copyText as copyToClipboard } from './clipboard';
import { createAccessState, reduceAccess } from './dashboard/accessReducer';
import { readClock } from './dashboard/clock';
import { explorationTotals } from './dashboard/exploration';
import { isFiltering } from './dashboard/filters';
import { conflictKey } from './dashboard/laneReducer';
import { sumLedgers } from './dashboard/ledger';
import type { RelayConnection } from './dashboard/relayConnection';
import { RelayPaths } from './dashboard/relayPaths';
import { createRoomState, reduceRoom } from './dashboard/roomReducer';
import { useAwayRecap } from './dashboard/useAwayRecap';
import { useCommandMenu } from './dashboard/useCommandMenu';
import { useDashboardState, viewFromParam } from './dashboard/useDashboardState';
import { useHotspots } from './dashboard/useHotspots';
import { useLaneViews } from './dashboard/useLaneViews';
import { useMyName } from './dashboard/useMyName';
import { usePlanControl } from './dashboard/usePlanControl';
import { useRelayConnection } from './dashboard/useRelayConnection';
import { useRoomCommands } from './dashboard/useRoomCommands';
import { useRoundTrip } from './dashboard/useRoundTrip';
import { useTaskRequests } from './dashboard/useTaskRequests';
import { useThemePref } from './dashboard/useTheme';
import { readViewParam } from './dashboard/useUrlState';
import { forgetRoomKey, rememberRoomKey, takeRoomKey } from './e2e';
import { normalizeRoomCode, roomLink, roomPath, roomWsUrl, shareLink } from './relayUrl';
import { createRoom, ownerToken, takeInviteSecret } from './roomAccess';
import { serverNowSeconds } from './serverClock';
import DashboardView from './v3/DashboardView';
import Header from './v3/Header';
import InviteView from './v3/InviteView';
import LanesView from './v3/LanesView';
import { CONN_LABEL, type V3Actions, type V3Model } from './v3/model';
import { buildCommands } from './v3/menuCommands';
import { CommandMenu, InviteContent, InviteSheet, Toasts } from './v3/Overlays';
import { PlanControls } from './v3/PlanControls';
import PlanView from './v3/PlanView';
import AnalyticsView from './v3/AnalyticsView';
import ConflictsView from './v3/ConflictsView';
import HistoryView from './v3/HistoryView';
import RoomBanners from './v3/RoomBanners';
import SettingsView from './v3/SettingsView';
import { useToasts } from './v3/useToasts';

const CONFLICT_PRUNE_INTERVAL_MS = 5_000;
/** How often derived "x ago" labels and lane statuses refresh with no traffic. */
const CLOCK_TICK_MS = 5_000;

export default function App() {
  const navigate = useNavigate();
  const { code: rawCode } = useParams<{ code: string }>();
  const roomId = normalizeRoomCode(rawCode ?? '');
  const wsUrl = useMemo(() => roomWsUrl(roomId), [roomId]);

  // What the relay says the room contains (dashboard/roomReducer.ts).
  const [room, updateRoom] = useReducer(reduceRoom, undefined, createRoomState);
  const { users, conflicts, tasks, brief, roomSettings, requireApproval, feedback, myVotes } = room;
  // Refreshes time-derived labels when no frames arrive. Deliberately coarse:
  // a 1 s tick here re-rendered the whole dashboard every second.
  const [, setClockMs] = useState(() => Date.now());
  // The open view also lives in ?view= so a filtered view is a shareable link.
  const [view, setView] = useState<AppView>(
    () => (viewFromParam(readViewParam(window.location.search)) ?? 'dashboard') as AppView,
  );
  const [highlightFile, setHighlightFile] = useState<string | null>(null);
  const [creatingRoom, setCreatingRoom] = useState(false);
  const [toasts, showToast, dismissToast] = useToasts();
  // The live connection (dashboard/relayConnection.ts), and its socket for the
  // hooks below that send on it.
  const connectionRef = useRef<RelayConnection | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  // End-to-end encrypted rooms: the passphrase (from #k= or pasted; never
  // sent to the relay). Read during the first render (main.tsx remounts App
  // per room), so the first connection already has it: no second connect,
  // never the old room's key.
  const [e2eKey, setE2EKey] = useState<string | null>(() => takeRoomKey(roomId));
  // Whether the relay let this dashboard in, and as what (dashboard/accessReducer.ts).
  // The first render takes the share link's #invite= secret from the address
  // bar (and strips it), so the first join already carries it.
  const [admission, updateAccess] = useReducer(reduceAccess, roomId, (id) =>
    createAccessState({ isOwner: ownerToken(id) != null, tabInvite: takeInviteSecret(id) }),
  );
  const { status, isOwner, access, accessNotice, joinRequests } = admission;
  // Bumped by "Ask again" to reconnect after a refusal.
  const [joinAttempt, setJoinAttempt] = useState(0);
  const { rttMs, rttHistory } = useRoundTrip(wsUrl);
  const [commandOpen, setCommandOpen] = useCommandMenu();
  const [inviteOpen, setInviteOpen] = useState(false);
  // How the relay names the files shown here.
  const [paths] = useState(() => new RelayPaths());
  const [, setThemePref] = useThemePref();
  // Session log, URL filters, prevented-collision stats, overlays, shortcuts.
  const nowSeconds = serverNowSeconds();
  const dash = useDashboardState({
    onNavigate: (next) => navigateTo(next),
    feedback,
    nowSeconds,
  });
  const [me, setMe] = useMyName(roomId);
  const historyAccess = {
    connected: status === 'connected',
    historyHours: roomSettings ? (roomSettings.history_hours ?? 0) : null,
    socketRef: wsRef,
  };
  const { recap, pickRecap, dismissRecap } = useAwayRecap({ roomId, ...historyAccess });
  const { hotspots, pickHotspots } = useHotspots({ ...historyAccess, log: dash.log, recapHistory: recap.history });

  const openSocket = (): WebSocket | null => {
    const ws = wsRef.current;
    return ws && ws.readyState === WebSocket.OPEN ? ws : null;
  };

  // Pause (anyone here), start and resume (owners) for the team's plan.
  const { control: plan, onReply: onPlanReply } = usePlanControl({
    brief,
    isOwner,
    connected: status === 'connected',
    send: (frame) => {
      const ws = openSocket();
      if (!ws) return false;
      ws.send(JSON.stringify(frame));
      return true;
    },
  });

  const commands = useRoomCommands({ admission, room, paths, openSocket, updateRoom, updateAccess, showToast });
  const { sendVote } = commands;
  const taskRequests = useTaskRequests({
    connected: status === 'connected',
    e2e: roomSettings?.e2e ?? false,
    hasKey: !!e2eKey,
    tasks,
    paths,
    openSocket,
    decoder: () => connectionRef.current?.decoder,
    showToast,
  });

  // The link to send teammates: with the room's invite secret (owners get
  // it from the relay; a tab opened from a share link holds it too) whoever
  // opens it comes straight in. Without one, the room link only asks.
  const inviteForLink = access?.invite_secret ?? admission.tabInvite;
  const shareUrl = inviteForLink ? shareLink(roomId, { invite: inviteForLink }) : roomLink(roomId);

  const highlightTimer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(highlightTimer.current), []);

  function navigateTo(next: AppView) {
    setView(next);
    dash.syncViewParam(next);
  }

  // Back/Forward (or a pasted link) changed ?view=: follow it. Views this
  // build does not list in URL_VIEWS are left alone. Adjusted during render
  // (React's pattern for state that follows a changing value), not in an effect.
  const [seenViewParam, setSeenViewParam] = useState(dash.viewParam);
  if (dash.viewParam !== seenViewParam) {
    setSeenViewParam(dash.viewParam);
    const fromUrl = viewFromParam(dash.viewParam) as AppView | null;
    if (fromUrl) setView(fromUrl);
  }

  useEffect(() => {
    // /r/abcd-2345 and friends settle on one canonical link, so the address
    // bar always matches what Share copies.
    if (roomId && rawCode !== roomId) {
      // Keep ?view= and filters: a shared filtered link survives the redirect.
      navigate({ pathname: roomPath(roomId), search: window.location.search }, { replace: true });
    }
  }, [rawCode, roomId, navigate]);

  useEffect(() => {
    const id = setInterval(() => setClockMs(Date.now()), CLOCK_TICK_MS);
    return () => clearInterval(id);
  }, []);

  useEffect(() => {
    const id = setInterval(() => updateRoom({ type: 'prune', clock: readClock() }), CONFLICT_PRUNE_INTERVAL_MS);
    return () => clearInterval(id);
  }, []);

  useRelayConnection({
    connectionRef,
    joinAttempt,
    roomId,
    wsUrl,
    e2eKey,
    socketRef: wsRef,
    paths,
    updateRoom,
    updateAccess,
    recordFeedEvent: dash.recordEvent,
    onPlanReply,
    onTaskReply: taskRequests.onReply,
    showToast,
  });

  const copyText = (label: string, text: string) => {
    void copyToClipboard(text).then((ok) => showToast(ok ? `${label} copied` : `Could not copy ${label.toLowerCase()}`));
  };

  const createNewRoom = async () => {
    setCreatingRoom(true);
    try {
      const code = await createRoom();
      showToast(`Room ${code} created; teammates need the new code`);
      navigate(roomPath(code));
    } catch {
      showToast('Could not create a room');
    } finally {
      setCreatingRoom(false);
    }
  };

  const showLane = (userId: string) => {
    navigateTo('agents');
    const file = users[userId]?.changes[0]?.file_path ?? null;
    setHighlightFile(file);
    window.setTimeout(() => {
      document.getElementById(`lane-${userId}`)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }, 50);
    window.clearTimeout(highlightTimer.current);
    highlightTimer.current = window.setTimeout(() => setHighlightFile(null), 8000);
  };

  // laneNow stands for "now" in what is derived per lane.
  const laneNow = Math.floor(nowSeconds / (CLOCK_TICK_MS / 1000)) * (CLOCK_TICK_MS / 1000);
  const views = useLaneViews({ room, log: dash.log, filters: dash.filters, laneNow });
  const { lanes, held } = views;

  const actions: V3Actions = {
    navigate: navigateTo,
    copyLink: () => copyText(inviteForLink ? 'Invite link' : 'Room link', shareUrl),
    copyText,
    newRoom: () => {
      if (!creatingRoom) void createNewRoom();
    },
    switchRoom: (code) => navigate(roomPath(code)),
    leaveRoom: () => navigate('/start'),
    openInvite: () => setInviteOpen(true),
    openCommand: () => setCommandOpen(true),
    openShortcuts: () => dash.setHelpOpen(true),
    openShare: () => dash.setShareOpen(true),
    releaseHold: commands.releaseHold,
    goFirst: commands.goFirst,
    ping: commands.ping,
    dismissConflict: (alert) => {
      updateRoom({ type: 'dismiss_conflict', key: conflictKey(alert) });
      showToast('Alert hidden on this dashboard');
    },
    toast: showToast,
    showLane,
    vote: sendVote,
    retryJoin: () => setJoinAttempt((n) => n + 1),
    refreshMergeOrder: () => connectionRef.current?.requestMergeOrder(0),
    pickRecap,
    dismissRecap,
    pickHotspots,
    setMe,
  };

  const model: V3Model = {
    roomId,
    wsUrl,
    view,
    status,
    rttMs,
    rttHistory,
    isOwner,
    me,
    settings: roomSettings,
    requireApproval,
    shareUrl,
    access,
    accessNotice,
    lanes,
    onlineIds: views.onlineUserIds,
    conflicts,
    conflictHistory: room.conflictHistory,
    held,
    log: dash.log,
    stats: dash.stats,
    prevention: dash.prevention,
    recap,
    hotspots,
    exploration: explorationTotals(room.explorationCounters),
    feedback,
    votes: myVotes,
    activity: room.activity,
    totalDiffs: views.totalDiffs,
    nowSeconds,
    laneNow,
    tasks,
    mergeOrder: room.mergeOrder,
    negotiations: room.negotiations,
    highlightFile,
    plan,
    actions,
  };

  // Built when the menu asks for it, not during this render (the actions
  // close over refs).
  const getCommands = () => buildCommands(actions, {
    isOwner,
    plan,
    toggleTheme: () => {
      const dark = document.documentElement.dataset.theme === 'dark';
      setThemePref(dark ? 'light' : 'dark');
      showToast(dark ? 'Light theme' : 'Dark theme');
    },
  });

  const filterBar = (
    <FilterBar
      filters={dash.filters}
      onChange={dash.setFilters}
      people={dash.people}
      agentKinds={dash.agentKinds}
      searchRef={dash.searchRef}
      resultLabel={
        view === 'agents' && isFiltering(dash.filters)
          ? `${views.visibleLaneIds.length} of ${views.displayUserIds.length} lanes match`
          : undefined
      }
    />
  );

  const inviteContent = (
    <InviteContent
      roomId={roomId}
      settings={roomSettings}
      requireApproval={requireApproval}
      shareUrl={shareUrl}
      hasInvite={inviteForLink != null}
      onCopy={copyText}
    />
  );

  let page: React.ReactNode;
  switch (view) {
    case 'dashboard':
      page = <DashboardView model={model} />;
      break;
    case 'agents':
      page = <LanesView model={model} users={users} views={views} filterBar={filterBar} />;
      break;
    case 'plan':
      page = (
        <PlanView
          brief={brief}
          tasks={tasks}
          nowSeconds={laneNow}
          connected={status === 'connected'}
          onCopy={copyText}
          controls={<PlanControls control={plan} compact />}
        />
      );
      break;
    case 'tasks':
      page = (
        <TasksView
          tasks={tasks}
          nowSeconds={laneNow}
          people={views.taskPeople}
          myTag={taskRequests.myTag}
          addBlocked={taskRequests.addBlocked}
          onAdd={taskRequests.addTask}
          onCancel={(id) => void taskRequests.cancelTask(id)}
        />
      );
      break;
    case 'timeline':
      page = (
        <TimelineView
          log={dash.log}
          filters={dash.filters}
          prevention={dash.prevention}
          feedback={feedback}
          votes={myVotes}
          onVote={sendVote}
          nowSeconds={nowSeconds}
          filterBar={filterBar}
          counter={null}
        />
      );
      break;
    case 'heatmap':
      page = (
        <HeatMapView
          log={dash.log}
          filters={dash.filters}
          nowSeconds={nowSeconds}
          filterBar={filterBar}
          onOpenFile={dash.showFileInTimeline}
        />
      );
      break;
    case 'conflicts':
      page = <ConflictsView model={model} />;
      break;
    case 'history':
      page = <HistoryView model={model} />;
      break;
    case 'replay':
      page = (
        <ReplayView
          roomId={roomId}
          historyHours={roomSettings?.history_hours ?? 0}
          settingsKnown={roomSettings != null}
          connected={status === 'connected'}
          socketRef={wsRef}
        />
      );
      break;
    case 'analytics':
      page = (
        <AnalyticsView
          model={model}
          scopes={room.decisionScopes}
          ledger={sumLedgers(room.ledgers)}
          e2e={roomSettings?.e2e ?? false}
        />
      );
      break;
    case 'notifications':
      page = <NotificationsSettings roomId={roomId} e2e={roomSettings?.e2e ?? false} />;
      break;
    case 'settings':
      page = (
        <SettingsView
          model={model}
          joinRequests={joinRequests}
          onSetRequireApproval={commands.setApprovalPolicy}
          onDecide={commands.decideJoin}
          onRotateInvite={commands.rotateInvite}
          onRevokeMember={commands.revokeMember}
        />
      );
      break;
    case 'invite':
    case 'docs':
      page = <InviteView>{inviteContent}</InviteView>;
      break;
  }

  return (
    <div className="v3-app">
      <Header model={model} />
      <div className="v3-body">
        <Sidebar
          view={view}
          onNavigate={navigateTo}
          conflictCount={conflicts.length + held.length}
          relayLive={status === 'connected'}
          relayLabel={CONN_LABEL[status]}
          rttMs={rttMs}
          expiresAt={roomSettings?.expires_at ?? null}
          nowSeconds={nowSeconds}
        />
        <main className="v3-sheet custom-scrollbar" id="main" key={view}>
          <RoomBanners
            model={model}
            admission={admission}
            hasKey={e2eKey != null}
            onKey={(key) => {
              rememberRoomKey(roomId, key);
              setE2EKey(key);
            }}
            onForgetKey={() => {
              forgetRoomKey(roomId);
              setE2EKey(null);
            }}
            onDecideJoin={commands.decideJoin}
            creatingRoom={creatingRoom}
          />
          {page}
        </main>
      </div>

      <MobileNav view={view} onNavigate={navigateTo} conflictCount={conflicts.length + held.length} />
      <CommandMenu open={commandOpen} getCommands={getCommands} onClose={() => setCommandOpen(false)} />
      <InviteSheet open={inviteOpen} onClose={() => setInviteOpen(false)}>
        {inviteContent}
      </InviteSheet>
      <ShareCardDialog open={dash.shareOpen} stats={dash.stats} onClose={() => dash.setShareOpen(false)} onNotice={showToast} />
      <ShortcutHelp open={dash.helpOpen} onClose={() => dash.setHelpOpen(false)} />
      <Toasts toasts={toasts} onDismiss={dismissToast} />
      {/* Kept for screen readers: what the notch shows visually. */}
      <span className="sr-only" aria-live="polite">
        {held.length ? `${held.length} edits held` : conflicts.length ? `${conflicts.length} overlaps` : ''}
      </span>
    </div>
  );
}
