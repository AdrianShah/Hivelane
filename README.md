<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/mascot-clear-dark.svg">
    <img src="docs/brand/mascot-clear.svg" alt="Hivelane logo" width="120">
  </picture>
</p>

<h1 align="center">Hivelane</h1>

<p align="center">
  <strong>Stops your team's AI agents from overwriting each other.</strong>
</p>

<p align="center">
  <a href="https://github.com/AdrianShah/Hivelane/actions/workflows/ci.yml"><img src="https://github.com/AdrianShah/Hivelane/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-blue.svg" alt="Python 3.12+">
</p>

You and a teammate both have a coding agent working in the same repo. Neither
agent knows the other exists, so you find out they changed the same function when
you merge. Hivelane checks before every edit, and holds the second agent back while
the first is in the same code.

<p align="center">
  <img src="docs/brand/demo.gif" alt="Maya's Claude Code is changing totals() in invoice.ts. Tomás's Codex tries to edit the same function and Hivelane blocks it: maya's claude-code is editing totals() in src/api/invoice.ts, 12 seconds ago." width="720">
</p>
<p align="center"><sub>A recreated example with made-up people. The block message is Hivelane's own.</sub></p>

It works with **Claude Code, Codex, Cursor and Gemini CLI**, so you don't all have
to use the same one.

> [!NOTE]
> Hivelane is an early hobby project. Expect rough edges, and please
> [tell us](https://github.com/AdrianShah/Hivelane/issues) what broke or got in
> your way.

## Getting started

You need two people, a git repo you both have cloned, and Python 3.12 or later with
[pipx](https://pipx.pypa.io/).

**1. Both of you: install it**

```bash
pipx install git+https://github.com/AdrianShah/Hivelane
```

**2. First person: start a room, from inside the repo**

```bash
hivelane up --relay wss://hivelane.onrender.com/ws
```

It asks before it adds anything: hooks for the agents you have, and a short note in
files like `AGENTS.md`, which you can commit or leave out. Then it prints an invite
link. Send that to your teammate privately: anyone who has it can join.

**3. Second person: join, from inside your own clone**

```bash
hivelane join "<invite link>"
```

**4. Try it.** Ask both agents to change the same function at about the same time.
The second one is held, and `hivelane open` shows you both agents live.

If something looks off, run `hivelane doctor`. `hivelane down` stops Hivelane on
your machine.

### Before you use it on real work

- **The relay above is a shared one for trying things out.** It runs on a free
  plan: it sleeps when nobody uses it, takes up to a minute to wake, and forgets
  its rooms when it restarts. If you see "Room not found", run
  `hivelane leave --forget`, then the `hivelane up` line above again, and send a new
  link. For anything you rely on, [run your own](docs/self-hosting.md).
- **Your file paths, diffs and prompts go to the relay** and to the people in your
  room. You can [share less, or encrypt it](docs/faq.md#what-leaves-my-machine).
- **If Hivelane breaks, your agents keep working.** Edits go ahead when the relay
  or the background daemon is down.
- **Some warnings are false alarms.** Blocks are for the same code; warnings are
  more cautious. `hivelane feedback` tells it which ones were useful.

More ways to install, and how to commit the room so a whole team joins by itself:
[Installing](docs/install.md) and [`hivelane up`](docs/cli.md#hivelane-up).

## How it works

![Each laptop's agent hook asks its daemon before an edit; the daemon sends edit_check to the relay, which answers allow, warn or block and streams a live feed to the dashboard](docs/brand/architecture.svg)

Before an agent writes a file, its hook asks the daemon on that laptop. The
daemon sends an `edit_check` to the relay, which knows who in the room is
editing what and answers **allow**, **warn** or **block**. The relay streams
every intent, plan, diff and decision to the dashboard over WebSocket. It
builds captions and conflict alerts from room state and calls no AI model.

| Component | Description |
|-----------|-------------|
| [`hivelane/`](hivelane/) | The `hivelane` CLI. Installs agent hooks and runs one background daemon per machine that answers hooks on `127.0.0.1:4600`. |
| [`server/`](server/) | The relay. Manages rooms, broadcasts activity, answers pre-edit checks and raises conflict alerts. |
| [`frontend/`](frontend/) | The spectator dashboard. Live lanes, conflict alerts and analytics, at `<dashboard>/r/<ROOM>`. |
| [`editors/vscode/`](editors/vscode/) | VS Code, Cursor and Windsurf extension with status-bar info, file badges and pre-edit warnings. |
| `.hivelane.toml` | Optional per-repository config, committed to git, that records the room and relay for teammates. |

> [!WARNING]
> Do not expose the daemon port (4600) publicly or through a tunnel. It is
> intended to serve hooks on loopback only.

## What else it can do

- **[Live dashboard](docs/notifications.md).** What everyone's agents are working
  on, and where they overlap.
- **[Shared tasks](docs/tasks.md) and [plans](docs/kickoff.md).** A claimed task
  keeps other agents out of its files. Turn on [autopilot](docs/autopilot.md) and
  your agent takes the next one itself.
- **[Merge rehearsals](docs/ghost-merge.md).** Find out that two people's unpushed
  work will conflict before anyone opens a pull request.
- **[Prompt blame](docs/prompt-blame.md).** Which agent, prompt and task wrote a
  line.

Everything else is in the
[documentation](https://adrianshah.github.io/Hivelane/docs/), including
[every command](docs/cli.md), the
[configuration](docs/configuration.md), [how conflicts are
detected](docs/conflict-detection.md), the [security model](docs/security.md) and
the [FAQ](docs/faq.md).

## Development

[CONTRIBUTING.md](CONTRIBUTING.md) covers setting up a checkout, running the
relay, dashboard and CLI locally, and the tests. Pull requests are welcome. Please
follow the [Code of Conduct](CODE_OF_CONDUCT.md), and report security problems
privately as [SECURITY.md](SECURITY.md) describes.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attributions.
