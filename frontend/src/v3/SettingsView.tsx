import type { ReactNode } from 'react';
import Icon from '../components/Icon';
import RoomAccessPanel from '../components/RoomAccessPanel';
import ThemeToggle from '../components/ThemeToggle';
import { expiryLabel, rttLabel } from '../dashboard/roomLife';
import { DEFAULT_ROOM_SETTINGS, describeSettingsSource, describeWindows } from '../roomSettings';
import type { JoinRequest } from '../types';
import MePicker from './MePicker';
import PageHead from './PageHead';
import { CONN_LABEL, type V3Model } from './model';

/** Settings: how this dashboard connects, how it looks, and who may join. */
export default function SettingsView({
  model,
  joinRequests,
  onSetRequireApproval,
  onDecide,
  onRotateInvite,
  onRevokeMember,
}: {
  model: V3Model;
  joinRequests: JoinRequest[];
  onSetRequireApproval: (value: boolean) => void;
  onDecide: (requestId: string, approve: boolean) => void;
  onRotateInvite?: () => void;
  onRevokeMember?: (memberId: string) => void;
}) {
  const { actions } = model;
  const expiry = expiryLabel(model.settings?.expires_at, model.nowSeconds);
  const rows: [string, ReactNode][] = [
    ['Room', <span key="room" className="v3-mono">{model.roomId}</span>],
    ['Relay', <span key="relay" className="v3-mono break-all">{model.wsUrl}</span>],
    [
      'Status',
      <span key="status" className="inline-flex items-center gap-2">
        <span className={`v3-dot ${model.status === 'connected' ? 'is-live' : 'is-warn'}`} aria-hidden="true" />
        {CONN_LABEL[model.status]}
        {rttLabel(model.rttMs) ? <span className="v3-faint v3-mono">{rttLabel(model.rttMs)}</span> : null}
      </span>,
    ],
    [
      'You',
      <span key="you">
        <MePicker model={model} />
        <span className="block v3-label">
          Your name here, so the recap can say what affects you. Kept in this browser.
        </span>
      </span>,
    ],
    ['Room code', expiry ? `${expiry} (codes last a week from creation)` : 'Expiry not reported by this relay'],
    [
      'Conflict windows',
      <span key="windows">
        {describeWindows(model.settings ?? DEFAULT_ROOM_SETTINGS)}
        <span className="block v3-label">{describeSettingsSource(model.settings)}</span>
      </span>,
    ],
  ];
  return (
    <div className="v3-grid v3-grid--single">
      <div className="v3-main v3-enter">
        <PageHead title="Settings for this dashboard." sub="How it connects, how it looks, and who may join." />
        <section className="v3-section">
          <table className="v3-table">
            <tbody>
              {rows.map(([label, value]) => (
                <tr key={label}>
                  <td className="v3-muted" style={{ width: 180 }}>
                    {label}
                  </td>
                  <td>{value}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
        <section className="v3-section">
          <p className="v3-title" style={{ marginBottom: 12 }}>
            Appearance
          </p>
          <div className="flex flex-wrap items-center gap-3">
            <ThemeToggle showLabels />
            <button type="button" className="v3-btn v3-btn--secondary v3-btn--sm hidden md:inline-flex" onClick={actions.openShortcuts}>
              <Icon name="keyboard" size={14} /> Keyboard shortcuts <span className="v3-kbd">?</span>
            </button>
          </div>
        </section>
        <section className="v3-section md:hidden">
          <p className="v3-title" style={{ marginBottom: 12 }}>
            More views
          </p>
          <div className="v3-actions">
            {(
              [
                ['plan', 'Plan'],
                ['tasks', 'Tasks'],
                ['heatmap', 'Heat map'],
                ['history', 'History'],
                ['replay', 'Replay'],
                ['analytics', 'Analytics'],
                ['notifications', 'Notifications'],
                ['invite', 'Invite'],
              ] as const
            ).map(([id, label]) => (
              <button key={id} type="button" className="v3-btn v3-btn--secondary v3-btn--sm" onClick={() => actions.navigate(id)}>
                {label}
              </button>
            ))}
          </div>
        </section>
        <section className="v3-section">
          <RoomAccessPanel
            isOwner={model.isOwner}
            requireApproval={model.requireApproval}
            requests={joinRequests}
            connected={model.status === 'connected'}
            onSetRequireApproval={onSetRequireApproval}
            onDecide={onDecide}
            access={model.access ?? null}
            shareUrl={model.access?.invite_secret ? model.shareUrl : undefined}
            onCopy={(value) => actions.copyText('Invite link', value)}
            onRotateInvite={onRotateInvite}
            onRevokeMember={onRevokeMember}
          />
        </section>
        <section className="v3-section">
          <div className="v3-actions">
            <button type="button" className="v3-btn v3-btn--secondary" onClick={actions.copyLink}>
              <Icon name="link" size={15} /> Copy room link
            </button>
            <button type="button" className="v3-btn v3-btn--secondary" onClick={actions.newRoom}>
              <Icon name="plus" size={15} /> New room
            </button>
            <button type="button" className="v3-btn v3-btn--ghost" onClick={actions.leaveRoom}>
              <Icon name="logout" size={15} /> Leave room
            </button>
          </div>
        </section>
      </div>
    </div>
  );
}
