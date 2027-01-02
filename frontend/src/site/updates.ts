/**
 * Posts and changelog entries for /updates, newest first. One list for both,
 * so the blog and the changelog cannot drift apart; `kind` drives the filter.
 * Add an entry here when a notable pull request merges.
 */
export type UpdateKind = 'changelog' | 'post';

export interface Update {
  slug: string;
  date: string; // YYYY-MM-DD
  kind: UpdateKind;
  title: string;
  summary: string;
  items?: string[];
  prs?: number[];
}

export const UPDATES: Update[] = [
  {
    slug: 'faster-site-steadier-plans',
    date: '2027-01-01',
    kind: 'changelog',
    title: 'A faster site and steadier plans',
    summary: 'The website loads faster, an agent keeps its tasks when Hivelane restarts, and a few small things are fixed.',
    items: [
      'A first visit to the website downloads over a third less, because the dashboard is only fetched when you open a room.',
      "When Hivelane restarts on your machine, an agent's plan finds its tasks again instead of adding each one a second time.",
      'A conflict alert names the time window your room is set to. It always said one minute before.',
      'hivelane order goes to the front of the line, so it no longer runs out of time after a reconnect.',
      'In the access settings, members who are online have a green dot, and the small charts no longer cover the text beside them.',
      'The Conflicts page shows every held edit on a file. It showed only the one held longest.',
      'After a lost connection, the dashboard no longer lists the same requests between agents a second time.',
      'A plan that an agent makes while it is offline becomes tasks as soon as the connection is back.',
      'If you run your own relay: rate limits now refill bit by bit instead of all at once, and the dashboard no longer allows scripts from the Tailwind CDN or inline styles.',
    ],
    prs: [194, 196, 198, 205, 206, 207, 208, 213, 214, 215],
  },
  {
    slug: 'while-you-were-away',
    date: '2026-12-28',
    kind: 'changelog',
    title: 'While you were away, and conflict hotspots',
    summary:
      'The dashboard now tells you what you missed and what needs you, and which files your agents keep colliding in.',
    items: [
      'Come back after a minute or more and a card sums up the time you were gone: finished tasks, who edited what, and any edits still held or files still overlapping.',
      'Pick your name and the card opens with what affects you, such as a teammate waiting for your edit or a change to a file you worked on.',
      'Click a line to see the edits behind it, recap the last hour or today, or copy the recap as text for a standup.',
      'Conflict hotspots lists the files with the most collisions, who was involved, and, when there is a clear pattern, what might stop it.',
      'To recap time when the dashboard was closed, turn on room history with history_hours in .hivelane.toml. It is off by default.',
      'If the relay restarts and loses a room you started, running hivelane up again now creates a new one and prints an invite that works.',
    ],
    prs: [174, 175, 176, 177, 185, 186],
  },
  {
    slug: 'shared-plans-and-autopilot',
    date: '2026-12-24',
    kind: 'changelog',
    title: 'Shared plans and autopilot',
    summary:
      'Explain an idea to your agent and it writes a plan the whole room can build from. If you turn autopilot on, your agent takes the next task when it finishes one.',
    items: [
      'hivelane kickoff turns a conversation, notes or a transcript into a shared brief and tasks. Nobody can claim them until someone starts the plan.',
      'The dashboard has a Plan view, and anyone in the room can pause new work.',
      'Tasks can reserve whole directories, before the files in them exist.',
      'A task can wait until the work it builds on has landed, by pull request or push, following the rules GitHub has for the repo.',
      'hivelane autopilot is off by default. You read the plan and approve it once; anything edited afterwards needs your approval again, and your agent still asks for its usual permissions.',
      'hivelane github mirror shows the tasks as GitHub issues. It is off by default and refused in encrypted rooms.',
      'Running hivelane up again in a new repo with no remote keeps the same room.',
    ],
    prs: [167, 168, 169, 170, 171],
  },
  {
    slug: 'join-page-and-mac-bee',
    date: '2026-12-24',
    kind: 'changelog',
    title: 'Join page and menu bar fixes',
    summary: 'Two small fixes to the invite page and the Mac menu bar bee.',
    items: [
      'A long join command no longer pushes the invite page off centre.',
      'The menu bar bee no longer quits on macOS 27 when it has a label to show, and hivelane bee on says so if it stops right away.',
    ],
    prs: [165, 166],
  },
  {
    slug: 'cheaper-hooks',
    date: '2026-12-22',
    kind: 'changelog',
    title: 'Fewer tokens, fewer needless blocks',
    summary:
      'Hivelane now costs your agents far fewer tokens, and its warnings and blocks are more accurate. Run hivelane up again to get the new Claude Code hook.',
    items: [
      'In Claude Code, a blocked edit waits up to 25 seconds for its turn and then goes through, instead of being refused and retried.',
      'Agents are told once that the repo is connected, and get one short line for a harmless warning. You still see the details.',
      "Shared notes get shorter, then stop, as Hivelane's estimated cost nears 5 cents in a session. Blocks and real warnings are not cut for cost.",
      'A warning about the function a teammate just edited no longer says it is safe to proceed.',
      'Edits to top-level code far apart in a file no longer block each other, and all common lockfiles are treated alike.',
      'Changed Java and C# methods are noticed, and agents editing a class that extends the changed one are told.',
      "Claude Code's cat, sed -n and grep now count as shared reads.",
    ],
    prs: [162],
  },
  {
    slug: 'security-fixes-dec',
    date: '2026-12-07',
    kind: 'changelog',
    title: 'Security fixes',
    summary: 'Security fixes across the CLI, daemon, relay and dashboard. Update to the latest version.',
  },
  {
    slug: 'agents-talk-to-each-other',
    date: '2026-11-28',
    kind: 'changelog',
    title: 'Negotiation, shared exploration and shell edits',
    summary:
      'Agents can now ask the agent holding a file for something specific, reuse what teammates already read, and get coordinated even when they edit through the shell.',
    items: [
      "Negotiation: when an edit is held, hivelane ask FILE '…' (or the MCP tool ask_holder) asks the holder's agent directly. The holder can reply or yield the file. Messages wait for your approval unless you trust that teammate.",
      "Shared exploration: when an agent starts reading where a teammate's agent already looked, it gets one short note with that agent's summary. It never blocks or warns. Share summaries with hivelane explore share.",
      'Shell edits: every adapter now hooks the shell tool, so sed -i, redirects, mv/cp/rm, git checkout -- path and formatters get the same edit check as editor edits.',
      'Fixed rooted shell paths resolving differently on Windows with Python 3.12 and 3.13.',
    ],
    prs: [132, 133, 134, 135],
  },
  {
    slug: 'before-the-pull-request',
    date: '2026-11-28',
    kind: 'changelog',
    title: 'Ghost merge, merge order, prompt blame and outcomes',
    summary:
      'Four features that catch trouble before anyone opens a pull request, and show whether the warnings were worth it.',
    items: [
      "Ghost merge: the daemon rehearses merging teammates' in-flight work into a scratch copy and warns about neighbouring-line conflicts, plus semantic breaks if you set a check command. Your working tree is never touched.",
      'Merge order: when unpushed work overlaps, the relay suggests who should land first so the rebase falls where it costs least. See hivelane order and the Merge order card.',
      'Prompt blame: hivelane blame FILE:LINES shows which agent wrote each range, from which prompt and task. Records stay on your machine as git notes.',
      'Outcomes: each warning is later labelled from what really happened, noisy warning types are down-ranked, and hivelane stats and the dashboard show a ledger of collisions prevented and false alarms.',
      'The dashboard detects each agent type on its own, gives worktree sessions their own row, and nests subagents under their chat.',
      'The README, install guide and security policy now describe the public repository.',
    ],
    prs: [125, 126, 127, 128, 129, 130, 131],
  },
  {
    slug: 'security-cleanup-nov',
    date: '2026-11-27',
    kind: 'changelog',
    title: 'Code scanning cleanup and a new e2e key version',
    summary: 'The last open CodeQL alerts are closed, and end-to-end encryption moves to key version 3.',
    items: [
      'Store logs carry only a short, cleaned room-code prefix, never a full room code.',
      'E2E keys use a single v3 derivation with the same PBKDF2 and HKDF schedule and new salts.',
      'Maintainer-only files are no longer tracked in the repository.',
    ],
    prs: [121, 122, 123, 124],
  },
  {
    slug: 'unpushed-work',
    date: '2026-11-26',
    kind: 'changelog',
    title: "Warnings about teammates' unpushed work, and joining without a config",
    summary:
      "Hivelane now warns when a teammate has uncommitted or unpushed changes to the file you're about to edit, and joining a room no longer needs a committed .hivelane.toml.",
    items: [
      'The daemon reports uncommitted and unpushed files with the symbols they touch. An edit to the same file or symbol gets a "pull or coordinate first" warning.',
      "A plain hivelane up in a clone finds the room from a one-way hash of the repo's remote. An owner still approves every join.",
      'hivelane invite prints one link with everything a teammate needs, and hivelane join <link> sets the repo up from it.',
      'Agent step plans (Claude Code to-dos, Codex plans) become claimed tasks on the board, and each step reserves the files it edits.',
      'Dependency updates: FastAPI 0.165, react-router 7.18.6, Astro 7.4.13 and more.',
    ],
    prs: [106, 107, 108, 111, 112, 113, 114, 116, 117],
  },
  {
    slug: 'desktop-bee',
    date: '2026-11-24',
    kind: 'changelog',
    title: 'A room-status bee on your desktop',
    summary:
      "If you never open the dashboard, hivelane up now starts a small bee in the macOS menu bar, the Windows system tray or at the edge of a Linux screen. It's green when all is clear, amber for an overlap or ping, and red when an edit is held.",
    items: [
      'On Windows the bee is the animated logo bee, uses about 11 MB, and has a click menu with the room status and a link to the dashboard.',
      'On macOS the menu bar shows the logo bee too.',
      'The landing page was reworked.',
    ],
    prs: [104, 105, 115, 116],
  },
  {
    slug: 'dashboard-v3',
    date: '2026-11-20',
    kind: 'changelog',
    title: 'Dashboard v3, room tasks and no more API keys',
    summary:
      'A redesigned dashboard, a shared task list whose claims reserve files, and a relay that never sends anything to a third party.',
    items: [
      'Dashboard v3: a headline sentence, key numbers with trends, lane rows, an activity rail, a command menu (Cmd/Ctrl+K), and owner actions to release a hold, reorder a queue or ping an agent. Rooms now show when they expire.',
      "Room tasks: add, claim, update and close tasks from the CLI or MCP. Claiming a task reserves its files, so other people's agents are blocked from editing them while the lease runs.",
      'The Gemini integration is gone. The relay needs no API key, and captions and conflict alerts are rule-based, so prompts and diffs never leave the relay.',
      'Two agents can share a file more reliably: editing different functions, adding imports or changing different constants no longer causes false blocks.',
      'Each agent, subagent and editor gets its own lane. Agents in the same chat never block each other.',
    ],
    prs: [93, 95, 96, 100, 101, 102, 103],
  },
  {
    slug: 'vscode-extension',
    date: '2026-11-09',
    kind: 'changelog',
    title: 'VS Code extension ready for the Marketplace',
    summary:
      'The editor extension is ready for its first public release (0.2.0, preview) on the VS Code Marketplace and on Open VSX, where Cursor and Windsurf get their extensions.',
    items: [
      'The extension now stays off until you run a Hivelane command, so it never runs in projects that do not use it.',
      'If the hivelane CLI is missing, it points you to the install guide.',
      'Dependency updates: websockets 17.4, Vite 8.3.8, Starlight 0.43 and more.',
    ],
    prs: [74, 75, 76, 77, 79, 80, 82, 83, 85, 87, 88, 89, 91, 92],
  },
  {
    slug: 'security-alerts-nov',
    date: '2026-11-03',
    kind: 'changelog',
    title: 'Security alert fixes',
    summary: "A pass over the repository's code scanning, Dependabot and secret scanning alerts.",
    items: [
      'The dashboard drops feed frames whose ids could pollute object prototypes.',
      'Relay logs escape control characters, so a chosen name or path cannot forge a log line.',
      'The daemon spawn lock is readable by its owner only.',
      'The live dashboard and replay now share one lane reducer, so they can no longer disagree.',
    ],
    prs: [72, 73],
  },
  {
    slug: 'first-room-tour',
    date: '2026-11-02',
    kind: 'changelog',
    title: 'A guided first room',
    summary:
      'New rooms open with a four-step walkthrough: what a room is, the command that connects your agent, the link to share with your team, and what the board will show. It runs once per browser, from Create room or from New room inside the dashboard, and an empty room offers it again as Take the tour.',
    items: [
      'The architecture page in the docs uses the same diagram as the landing page.',
      'The docs home title is centered properly.',
    ],
  },
  {
    slug: 'site-polish',
    date: '2026-11-02',
    kind: 'changelog',
    title: 'Calmer site, softer light mode',
    summary: 'A round of polish on the public site and the dashboard theme.',
    items: [
      'The landing hero is centered, and a new diagram shows how a check travels from hook to daemon to relay to dashboard.',
      'Open dashboard is now just create or join a room, with nothing competing for attention.',
      'Light mode uses off-white surfaces and a dimmer page, in the dashboard and the docs.',
      'Dependency updates: FastAPI 0.162, Astro 7.4.4, Starlight 0.42.8, react-router 7.18.5 and more.',
    ],
    prs: [60, 64, 65, 66, 67, 68, 70],
  },
  {
    slug: 'new-site',
    date: '2026-10-29',
    kind: 'changelog',
    title: 'A proper home for Hivelane',
    summary:
      'The public site grows up: a full landing page, this updates feed, an About page, and privacy, terms and security pages. The room launcher moved to /start, and the docs were regrouped by task.',
  },
  {
    slug: 'daemon-peer-auth',
    date: '2026-10-27',
    kind: 'changelog',
    title: 'Security hardening round',
    summary: 'A pass over every trust boundary between the daemon, the relay and the dashboard.',
    items: [
      'The daemon proves it holds the token before any client sends data to it.',
      'An auto-adopted repository can no longer turn off transport security or redaction.',
      "Teammates' plan text is cleaned before it reaches Claude Code.",
      'Dashboard connections are capped per room, and owner tokens are bound to the relay that issued them.',
      'The Gemini caption cache is scoped to the room and the diff.',
    ],
    prs: [61, 62],
  },
  {
    slug: 'meet-the-bee',
    date: '2026-10-25',
    kind: 'changelog',
    title: 'Meet the guard bee',
    summary:
      'A new logo and mascot, bee avatars that animate per agent state, a theme toggle that the docs and dashboard share, and a round of UI polish.',
    prs: [52, 53, 54, 55, 56],
  },
  {
    slug: 'landing-and-fixes',
    date: '2026-10-24',
    kind: 'changelog',
    title: 'New landing page and admission fixes',
    summary: 'A redesigned home page with a live-lane preview, a fix for a join-approval race, and steadier CI.',
    prs: [41, 49, 50, 51],
  },
  {
    slug: 'alpha',
    date: '2026-10-21',
    kind: 'post',
    title: 'Hivelane is in alpha',
    summary:
      'Hivelane started as a way to stop two AI agents from rewriting the same file on the same afternoon. It is now ready for a small group of teams to try. Here is what to expect.',
    items: [
      'The dashboard is hosted; the relay can be your own or the alpha relay.',
      'Install from GitHub for now. PyPI, Homebrew, Scoop and npm follow the first tagged release.',
      'Expect rough edges, and please open an issue for every one you hit.',
    ],
    prs: [35, 40],
  },
  {
    slug: 'foundations',
    date: '2026-10-20',
    kind: 'changelog',
    title: 'Pre-edit checks, lanes and conflict radar',
    summary:
      'Six roadmap phases landed together: pre-edit checks, per-agent lanes, conflict radar, heat map and timeline views, notifications and replay, CI/CD and GitHub Pages.',
    prs: [1, 2, 3, 4, 5, 6, 13],
  },
];
