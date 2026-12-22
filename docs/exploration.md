# Shared exploration memory

Agents spend a large share of every task reading: opening files, grepping,
globbing. With several agents working in the same repo, each one re-reads
what another read a few minutes earlier. Hivelane records what every agent in
the room reads and searches. When an agent starts reading in an area a
teammate's agent already covered, it gets one short note through its own
context channel, and can skip what it does not need:

> Hivelane shared notes: bob's agent already read 12 files under server/auth/
> (session.py, tokens.py, middleware.py, jwt.py and 8 more), 9 min ago; its
> summary of server/auth/, in its own words: 'Sessions are created in
> session.py and checked by middleware.py; tokens rotate hourly in tokens.py'.
> Reuse what it found and skip re-reading files you do not need in full.

The note is context only. It never blocks, warns or approves anything.

## What is captured

| Agent | Tools | Hook | Where the note goes |
|-------|-------|------|---------------------|
| Claude Code | `Read`, `Grep`, `Glob`, and simple read-only `Bash` commands (as for Codex, below, without plain listings such as `ls`) | `PreToolUse` (matcher `Read\|Grep\|Glob`, and the `Bash` entry) | `hookSpecificOutput.additionalContext`, before the read |
| Codex | simple read-only shell commands (`cat`, `sed -n`, `head`, `nl`, `rg`, `grep`, `find`, `ls`, ...) | `PostToolUse` (the `Bash` entry [shell edits](conflict-detection.md#shell-commands) also use) | `hookSpecificOutput.additionalContext` |
| Gemini CLI | `read_file`, `read_many_files`, `glob`, `grep_search`, `list_directory` | `AfterTool` | `hookSpecificOutput.additionalContext` (appended to the tool result) |
| Cursor | `Read`, `Grep` | `postToolUse` | `additional_context` |

`hivelane up` (or `hivelane hook install`) adds these hook entries; run it
again after upgrading so existing installs get them. Shell parsing is
best effort: anything with redirections, command substitution or a command it
does not know is ignored rather than guessed at. Each read hook is one more
`hivelane hook` process per read, the same fast path edits use: the daemon
answers from memory and never waits on the relay for a read.

For each read the daemon keeps the repo-relative path and its directory (the
"area"). For a search it keeps the scope (the directory searched); the search
pattern stays on your machine. Paths outside the repo, under `.git/` or
matching your `ignore` globs are not recorded.

## Summaries

An agent that has explored an area can publish a short summary (at most 600
characters, redacted like everything else that leaves your machine):

```sh
hivelane explore share --area server/auth "Sessions are created in session.py and checked by middleware.py; tokens rotate hourly in tokens.py"
hivelane explore show      # what teammates' agents read and summarised here, and what it saved
```

Agents with only MCP tools use `share_exploration(area, summary, files?)` and
`explored_here()`. The managed `AGENTS.md` section and the MCP instructions
ask agents to share a summary after exploring an area. A teammate's summary is
quoted as theirs, flattened to one line and capped before it reaches your
model.

## When notes are given

Notes are rare by design:

- only when a teammate's agent (or another agent on this machine) read at
  least 3 files in the area you are reading in, at least 2 of which you have
  not read yourself, or published a summary of that area or a directory
  above it;
- at most one note per session every 20 seconds and 15 per session;
- once per teammate and area: a note is repeated only when that teammate
  publishes a newer summary;
- reads older than an hour do not count;
- capped at 700 characters, naming at most 4 files;
- within a budget: Hivelane estimates what its own text costs each session (at
  a frontier model's list prices, a refused edit counted as a step of its own).
  From half of $0.05 on, notes are at most 260 characters, and they stop before
  the budget is passed. A session of more than about 100 tool calls earns more
  at the same rate. Blocks and warnings count towards the estimate but are
  never shortened or dropped for it.

## Measuring the value

`hivelane status` prints a line per repo, and the dashboard's "Collisions
prevented" card adds a line for the room:

```
      shared exploration (summaries): 6 notes to your agents; ~9 re-reads avoided (~14,200 tokens, net of the notes); 31 duplicate reads seen
```

The numbers are meant to be defensible, so they err low:

- **duplicate reads seen** is measured: a session's first read of a file
  another agent read within the last hour. It is the size of the problem,
  notes or not.
- **re-reads avoided** is an estimate. For each note, once 15 minutes have
  passed, Hivelane counts the files the note named that the agent had not read
  before the note and did not read after it, but only if the agent kept
  working in that area afterwards (another read or an edit there), and at most
  3 per note. An agent that moved elsewhere is credited nothing. There is no
  control group: we cannot know what an agent would have read, which is why
  each note is capped.
- **tokens saved** is an estimate too: for the files counted above, their
  size divided by 4 (at most 4,000 tokens each), the smallest files first,
  minus the tokens every note delivered cost (its length divided by 4), never
  below zero.

Counters live in the daemon's memory and restart with it. Each daemon reports
its counters to the room, and the dashboard sums them.

## Turning it off, and how much is shared

In `.hivelane.toml` (or your personal `~/.hivelane/config.toml`):

```toml
exploration = "summaries"   # default: paths read and published summaries are shared
# exploration = "paths"     # paths are shared; summaries stay on this machine
# exploration = "local"     # nothing leaves this machine; its own agents still share
# exploration = "off"       # nothing is recorded and no notes are given
```

`true` means `"summaries"` and `false` means `"off"`. When both files set it,
the stricter value wins: a personal file can share less than the team's
setting, never more.

## The relay

The relay keeps one record per member and repo: the newest 300 paths and 20
summaries, each dropped an hour after it was last reported, and at most 48
records per room (the least recently updated go first). Operators can change
these with `HIVELANE_EXPLORATION_TTL_SECONDS`,
`HIVELANE_EXPLORATION_MAX_PATHS`, `HIVELANE_EXPLORATION_MAX_SUMMARIES` and
`HIVELANE_EXPLORATION_MAX_RECORDS` ([configuration](configuration.md#relay-server)).
Daemons batch reads into one `exploration` message every 5 seconds; the relay
drops a second report for the same repo within a second. Exploration updates
are not kept in the room's replay history. Wire format:
[`exploration`](protocol.md#exploration) and
[`exploration_update`](protocol.md#exploration_update).

## End-to-end encrypted rooms

With `e2e = true` the relay sees only keyed `h:` hashes for every path and
area, and a summary's text and real paths travel only inside that summary's
own `exploration` e2e blob. A teammate's summary is shown only when that
blob opens under the room key; cleartext summary text or files (no blob, or
one that does not open) could be the relay's own and are dropped. A daemon
matches its own hashed paths against a teammate's, and names the teammate's
files by listing the directory it is reading in and hashing each entry, so
the note can still say `session.py`.
The counters are plain numbers in every room. What the relay can still see:
who read how many hashed files in which hashed directory, and when (stable
hashes, so it can tell two members read the same file). In a cleartext room
it sees the paths themselves and summary text. If that is too much, set
`exploration = "local"` (nothing about reads or summaries leaves your
machine; your own agents still share) or `"off"` (nothing is recorded). See
[security](security.md#shared-exploration-what-the-relay-sees).
