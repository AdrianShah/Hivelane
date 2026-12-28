import type { IconName } from '../components/Icon';
import type { AppView } from '../components/Sidebar';
import type { Command } from '../dashboard/commands';
import { PLAN_OP_LABEL, planOp } from '../dashboard/planControl';
import type { PlanControl } from '../dashboard/usePlanControl';
import { NAV_ITEMS } from './nav';
import type { V3Actions } from './model';

export interface MenuCommand extends Command {
  icon: IconName;
  run: () => void;
}

export function buildCommands(actions: V3Actions, extra: { toggleTheme: () => void; isOwner: boolean; plan: PlanControl }): MenuCommand[] {
  const views: MenuCommand[] = NAV_ITEMS.map((item) => ({
    id: `view:${item.id}`,
    label: item.label,
    group: 'Go to',
    icon: item.icon,
    keywords: item.id === 'agents' ? ['lanes', 'agents'] : item.id === 'conflicts' ? ['overlaps', 'held', 'resolve'] : item.id === 'plan' ? ['brief', 'kickoff'] : [],
    run: () => actions.navigate(item.id as AppView),
  }));
  const acts: MenuCommand[] = [
    { id: 'invite', label: 'Invite teammates', group: 'Actions', icon: 'invite', keywords: ['share', 'setup', 'join'], run: actions.openInvite },
    { id: 'copy', label: 'Copy room link', group: 'Actions', icon: 'link', keywords: ['share', 'url'], run: actions.copyLink },
    { id: 'theme', label: 'Toggle light or dark', group: 'Actions', icon: 'moon', keywords: ['theme', 'appearance', 'dark', 'light'], run: extra.toggleTheme },
    { id: 'share', label: 'Share the prevented-collisions card', group: 'Actions', icon: 'share', keywords: ['image', 'stats'], run: actions.openShare },
    { id: 'shortcuts', label: 'Keyboard shortcuts', group: 'Actions', icon: 'keyboard', hint: '?', run: actions.openShortcuts },
    { id: 'new', label: 'New room', group: 'Actions', icon: 'plus', keywords: ['create'], run: actions.newRoom },
    { id: 'leave', label: 'Leave room', group: 'Actions', icon: 'logout', keywords: ['exit', 'start'], run: actions.leaveRoom },
  ];
  const op = extra.plan.brief ? planOp(extra.plan.brief.state, extra.plan.isOwner) : null;
  if (op) {
    acts.unshift({
      id: 'plan',
      label: op === 'start' ? 'Start the plan' : op === 'resume' ? 'Resume the plan' : 'Pause new work on the plan',
      group: 'Actions',
      icon: op === 'pause' ? 'pause' : 'play',
      keywords: ['plan', 'autopilot', 'stop', 'agents'],
      // The strip with the button may not be on the open view: say how it went.
      run: () =>
        void extra.plan.run(op).then((failed) => actions.toast(failed ?? PLAN_OP_LABEL[op].done)),
    });
  }
  return [...views, ...acts];
}

