# Team briefs

A brief says what the team is building: the goal, the stack, the constraints,
what is out of scope, and the **contracts** (API routes, data shapes) that let
one part start before another exists. A room has one brief at a time. It is
published together with its [tasks](tasks.md), in one step, so nobody ever
sees half a plan.

This page is about what your daemon does with a brief. The messages it
exchanges with the relay are in [the wire protocol](protocol.md).

## Draft, live, paused

| State | What it means |
|-------|---------------|
| `draft` | Everyone sees it. Nobody can claim its tasks yet |
| `live` | Somebody started it. Its tasks can be claimed |
| `paused` | Agents working on their own take nothing new. People can still claim by hand |

Every publish gets a new revision number and has to name the one it replaces.
If a teammate published in the meantime, yours is refused as a conflict
instead of overwriting theirs.

## What is sent

Your daemon prepares the plan before anything leaves your machine:

- Secrets are [redacted](security.md) from every text, as in prompts and diffs.
- Files and areas matching your `ignore` globs are dropped, and so are paths
  outside the repo. The answer lists them (`ignored_files`, `ignored_areas`).
- Control, escape and bidirectional characters are removed.
- A plan that is too big is **refused, not cut**: nobody should build on a
  contract with its end missing.
- In a repo without an `origin` remote, the plan belongs to the whole room.
  Adding a remote changes the repo's identity, and tasks filed under the old
  one would disappear from the list.

| Limit | |
|-------|---|
| Brief | 8 KB in all, title 200 bytes |
| Tasks | 60 per plan |
| One task | title 200 bytes, body 2,000, check 500, 50 files, 20 areas, 10 dependencies |

## What your agent is told

On a prompt, each agent session gets the brief **once**, as one line of at
most 1,300 characters. A longer brief is shortened, the longest parts first,
and the line says how to read the rest. When the text changes later, the
session gets a short note naming the parts that changed, not the whole brief
again. Starting or pausing a brief changes no text, so it adds nothing.

This text counts towards Hivelane's own estimate of what its words cost a
session, which makes its shared notes shorter in turn.

Claude Code, Codex and Gemini CLI can take context on a prompt. Cursor cannot,
and Hivelane does not interrupt an edit for this, so ask a Cursor agent to read
the plan itself. Subagents get theirs from the agent that starts them.
`negotiation_context = false` in `.hivelane.toml` keeps briefs out of agents'
context, along with teammates' requests.

### Whose brief your agent may read

A brief is a teammate's words reaching your agent, so it follows the same
[trust levels](negotiation.md#trust-and-approval) as their messages:

| The brief | What your agent gets |
|-----------|----------------------|
| Published from your machine | All of it |
| You approved exactly this text | All of it |
| Its author is at `full` trust, under a name the relay binds | All of it, marked as a teammate's words and not your instruction |
| Its author is at `partial` | That a brief exists, and whose it is |
| Anyone else (the default) | That a brief exists, and that you have not approved it |

- **Approval is of the text.** If a word of the brief changes, the approval no
  longer applies. Starting, pausing or a new revision number does not matter.
- **"Published from your machine" goes by the text too**, not by the author's
  name, which a teammate restoring an old plan could have written.
- **Commands do not get around this.** For a brief that is held back, the
  daemon answers its commands and tools with the revision and state but without
  the text (`held: true`), because agents read that output. You can read the
  brief on the dashboard.
- **A brief never approves anything.** Your agent's own permission prompts
  apply as always, and Hivelane never runs a task's `check` command.

As with messages, this cannot stop an agent that runs arbitrary programs as
you: see [why your agent can't approve for you](negotiation.md#why-your-agent-cant-approve-for-you).

## When the relay loses the plan

The relay keeps rooms in memory only. A restart, or 30 minutes with nobody in
the room, clears the plan there. So each daemon keeps the last one it saw, in
`~/.hivelane/briefs/`, one file per room, readable by your account only. The
copy is brought up to date about once a minute, and right after a change to
the brief or a task change you make.

When your daemon rejoins a room that has no brief, it offers its copy back:

- Several daemons may do so at once. Each waits a moment, those with an older
  copy longer, and the relay accepts only the first.
- The relay accepts a copy only into a room with no brief and no team tasks.
- Nobody holds a claim afterwards, and no author counts as confirmed by the
  relay, so trust in an author does not let a restored brief through. Text you
  published or approved still counts.
- After more than 10 minutes away, a running plan comes back **paused**. Somebody
  has to resume it, in case things changed.
- Clearing a brief removes the copy on every connected machine, and on the
  others when they next join. One case is left: if a brief is cleared while
  your machine is away **and** the relay then restarts, nothing remembers the
  clear, and your copy can come back.

Copies older than 14 days are deleted, at most 32 rooms are kept, and a copy is
at most 1 MB. A very large plan loses its notes first, then its finished tasks.
Changes teammates made in the last minute before a restart can be missing.

## Encrypted rooms

In an [end-to-end encrypted room](security.md#end-to-end-encryption) all text
of the brief travels in a `brief` blob, and each task's in a `task` blob. File
paths and areas are sent as keyed hashes. Task keys become `k1`, `k2` and so on,
since a key like `billing-api` says something too. The relay still sees how many
tasks there are and how they depend on each other, who they are suggested for,
the brief's state and author, and how work lands.

Readable text in a brief from an encrypted room is ignored: only the relay
could have put it there. The local copy is stored unencrypted, under your
account like the room key itself, and is never offered to a room your daemon
has no key for.
