# Room tasks

A room has a shared task list. People and agents add tasks, claim one under a
lease, post progress notes and mark it done. A task can list the files it
covers, and **claiming the task reserves them**: while the claim lasts, a
teammate's agent that tries to edit one of those files is blocked with a
message naming the task. A task can also reserve whole directories
([areas](#areas)), for work whose files do not exist yet. Your own agents are not blocked. That includes every
chat you have open and every subagent they start.

Tasks live on the relay alongside intents and plans. Like those, they are kept
in memory: a relay restart, or a room that stays empty for 30 minutes, clears
the list.

## From the shell

```bash
hivelane task add "Add per-user rate limiting" --files server/api.py,server/limits.py
hivelane task add "Build the backend" --areas api,db/migrations
hivelane task add "Review the limiter" --after T1
hivelane task list
hivelane task claim --next             # the oldest task that is ready
hivelane task note T1 "limiter done, wiring the API next"
hivelane task done T1 "PR #42"
```

| Command | What it does |
|---------|--------------|
| `add TITLE [--body TEXT] [--files A,B] [--areas A,B] [--check COMMAND] [--landing pr\|push] [--after T1,T2] [--for NAME]` | Create a task. `--files` are reserved while it is claimed, and `--areas` names directories to reserve (`api`), for files that do not exist yet; `--check` is a command to run before calling it done; `--landing` makes the tasks after it wait until its work is on the shared branch; `--after` lists tasks that must finish first; `--for` suggests it for a teammate. |
| `import-github --label LABEL [--limit N]` | Add the repo's open GitHub issues with that label as tasks titled `#123 <issue title>` (needs the [GitHub CLI](https://cli.github.com), signed in). Issues that already have a task are skipped, so it is safe to run again. The other way round, see [GitHub issues mirror](github.md). |
| `list [--all] [--mine] [--json]` | Open and claimed tasks (`--all` adds finished ones). |
| `show ID [--json]` | One task with its details, check and notes. |
| `claim [ID \| --next] [--wait DURATION] [--lease DURATION]` | Claim a task. `--next` takes the oldest ready one; `--wait 10m` keeps trying while nothing is ready. Prints [the whole task](#what-a-claim-returns). |
| `renew ID [--lease DURATION]` | Extend your claim. |
| `note ID TEXT` | Post a progress note (creator or claimer). |
| `done ID [RESULT] [--pr N]` | Finish your claimed task; its files are free again. Its branch and commit are [recorded by themselves](#knowing-it-landed). |
| `release ID` | Give up your claim; the task is open again. |
| `cancel ID [REASON]` | Cancel a task you created or claimed. |

Durations read as `90`, `90s`, `30m`, `2h`. Commands work from anywhere inside
the repo, and the daemon sends them to that repo's room.

## From an agent

Agents with shell access can run the commands above. Agents connected through
`hivelane mcp` have the tools `task_list`, `task_show`, `task_add`,
`task_claim`, `task_note`, `task_done` and `task_release` (see [the CLI reference](cli.md#hivelane-mcp)).

To hand an idle agent work, tell it to **grab the next task**. The MCP
instructions (and `hivelane mcp --agents-md`) tell it to call `task_claim`
with `next: true`, or `hivelane task claim --next` from a shell, and to work
on what that returns.

### What a claim returns

Claiming a task, from the shell or through MCP, returns all of it, so the
agent does not start from a title alone:

- the body, files, areas and check, and how the work is meant to land;
- what each task it builds on came to: its result, branch and pull request,
  and whether that work has landed;
- the five most recent notes.

`task_show` returns the same without claiming.

The text comes from whoever wrote the task, not from your user, and it says so
first: who wrote it, that it describes the work, and that it grants no
permission. A name typed into the dashboard is marked as unchecked. Free text
is set off with `| `, control characters are removed, and long text is cut
short with a note. Hivelane never runs a task's check: the agent does, or not,
under its own permission rules.

### When a task cannot be claimed

A refused claim says what the task is waiting for:

```text
hivelane: T2 is waiting for T1 (done by bob, not landed yet, branch scaffold, PR #12)
hivelane: T3 is part of a draft plan; it can be claimed once someone starts the plan
```

`claim --next` with nothing ready explains the tasks that are held up the same
way, and `--wait` keeps trying through all of these.

`task add` tells you if your daemon or relay is too old for `--areas`,
`--check` or `--landing`: the task is created without them.

## Agent plans

When a coding agent writes a step plan, each step becomes a room task by
itself, claimed under your name and marked as that agent's plan
(`source: "agent_plan"`, with the agent's lane). Teammates see what your
agent intends to do, step by step, before it touches anything.

| The agent's plan | The room task |
|------------------|---------------|
| a new step | created and claimed by you at once |
| `pending` | claimed, not active: it reserves nothing |
| `in_progress` | the **active** step: it reserves its files |
| `completed` | done |
| removed from the list | cancelled |

A step starts with no files. While it is in progress, every file the agent
edits is attached to it, so the reservation grows with the work and is freed
when the step is done. Re-sent lists update the same tasks: steps are matched
by the agent's own id, then by their text, then by their place in the list
(a step reworded in place keeps its task). Plan steps are never offered by
`claim --next`, and a plan holds at most 30 steps.

Which agents: **Claude Code** (its `TodoWrite` tool, and the `TaskCreate` /
`TaskUpdate` tools newer releases use) and **Codex** (`update_plan`, if Codex
runs hooks for that tool; this is not confirmed, and if it does not, nothing
happens). Cursor and Gemini CLI do not expose a plan in their hooks, so their
work shows up only as edits.

The daemon does this in the background, after the hook has answered, so it
adds nothing to an agent's tool calls. A pending step is held for 8 hours
between updates, the active step 30 minutes (renewed by the agent's edits and
by each new list).

Restarts do not make duplicates:

- **Your daemon restarts.** The next time the agent updates its plan, the
  daemon goes on with the tasks it made before, and takes back claims that
  lapsed meanwhile. Until that update, newly edited files are not attached to
  the step. If a teammate has claimed one of the tasks, it is theirs and is
  left alone.
- **The relay loses the room's tasks.** With the agent's next update, the steps
  still to do are created again, once. (After both restarted, a step that the
  agent only marks as started, without its text, stays away until its text
  comes too.)

For this the daemon keeps one small file per plan in `~/.hivelane/plans/`,
readable by your account only. It holds task ids and states, and keyed hashes
instead of any text, in encrypted rooms and in others. At most 64 plans are
kept, and one that has not changed for 7 days is deleted.

To turn it off for a repo, set `plan_tasks = false` in `.hivelane.toml` (or in
your personal config, for every repo on your machine).

## Rules

- **Ready.** A task is ready when it is open and every task it depends on is
  done or cancelled. If a dependency tracks [landing](#landed-not-just-done),
  done is not enough: its code must have landed too. A draft, which belongs to
  a plan nobody has started, is never ready. `claim --next` picks the oldest ready task in the repo:
  one suggested for you first, then one suggested for nobody, then any. A
  task without a repo (a dashboard's, in a room with several repos) belongs
  to every repo.
- **Lease.** A claim lasts 30 minutes unless you set `--lease` (1 minute to
  8 hours). When the lease runs out, the task is open again. A claim is
  renewed by `renew`, and also automatically whenever one of the task's
  files is edited under the name that claimed it. Edits from your other
  lanes (`adrian-claude`) do not renew it: the relay cannot verify that a
  lane belongs to you, so run `renew` for long work in a lane. A disconnect
  does not drop the claim.
- **Who claims.** Tasks are claimed under your main name in the room
  (`adrian`), whichever chat or tool ran the command. All of your lanes
  (`adrian-claude`, `adrian-cursor`, `adrian-explore-3f2a`) can then edit the
  reserved files.
- **Who may change a task.** Anyone may add or claim a task. Only the claimer
  may renew, release or finish it. The creator or the claimer may add notes
  or cancel it. A task added from a dashboard can be cancelled by that
  dashboard, or by a member once they have claimed it.
- **Reservations.** A teammate's edit to a reserved file is blocked
  (`scope: "task"`) with a reason that names the task, such as
  `server/api.py is reserved by adrian's task T1 "Add per-user rate limiting"
  (18 min left on its lease)` (in an encrypted room the relay cannot read the
  title, so the reason gives the id only), and a hint to pick other work from
  `hivelane task list` or take one with `hivelane task claim --next`. Someone actively editing the file right now
  still takes precedence: their edit is reported as usual. A reservation does
  not put anyone in the file's [wait queue](protocol.md#wait-queues).
- **Areas.** See [below](#areas).
- **Limits.** 200 open and claimed tasks per room, plus the 50 most recently
  finished. A finished task that others still wait for, because it has not
  landed, is kept past those 50 and counts towards the 200. Titles
  up to 200 bytes, bodies 2,000, notes, results and checks 500, up to 50 files,
  20 areas and 10 dependencies per task, and 20 notes per task. Of the open
  tasks, at most 50 may come from dashboards.

## Landed, not just done

"Done" does not mean a teammate can use the code: it may still sit on one
machine, or in a pull request. A task can therefore say how its work reaches
the shared branch, by a direct push or by a pull request. When such a task is
done, it records its branch, commit and pull request, and the tasks that
depend on it stay closed until the work has **landed**.

- Landed means the commit is on the shared branch, or the pull request was
  merged. The relay cannot see your git repository, so it takes the word of
  whoever finished or created the task. If the task was added from a dashboard,
  only whoever finished it counts.
- A cancelled task holds nothing up.
- A task that does not track landing works as it always has: done is enough.

A task can also carry a **check**, a command to run before calling it done. It
is advice to the agent, which runs it under its own permission rules. Hivelane
never runs it, and drops one that comes from a dashboard.

Tasks also show whether the relay can vouch for the name of whoever created
them. That stops as soon as someone else edits the task.

## Areas

An area is a directory, relative to the repo root: `api` covers everything
under `api/`, whether or not it exists yet, and nothing in `apix/`. `api/`
and `api/**` mean the same. The whole repo, a path with `..`, a directory
outside the repo or an ignored one cannot be an area, and other patterns
(`api/*/models`) are not supported; `task add` says which it left out.

- **The most specific reservation decides.** A task that names a file beats
  any area, and `api/auth` beats `api`. So you can claim `api/auth` while
  adrian holds `api`: that folder is then yours, and adrian's agents are the
  ones blocked there.
- **Two claims on the same area**: the earlier claim holds it.
- **Shared files only warn.** Manifests, lockfiles and similar files (the
  [always-warn list](conflict-detection.md)) inside someone's area give a
  warning instead of a block, because any task may need to add a dependency.
  To block one, name it in the task's files.
- **The lease** is renewed by the claimer's edits anywhere in the area.
- **What a blocked agent sees**: `api/users.py is in api/, reserved by
  adrian's task T1 "Build the backend" (18 min left on its lease)`, and a
  hint to pick other work outside `api/`.

## Knowing it landed

When a task tracks its landing, the tasks after it open once its code is on
the shared branch. Nobody has to report that. Your daemon does it.

**When a task is finished**, the daemon records the branch and commit that hold
the work. It looks in the directory the task was finished from, then in the
repo's other recent branches and worktrees. If changes are still uncommitted,
or it cannot tell which branch has the work, it records no commit and says so,
because a wrong one could open the next task too early. Commit the work and it
is picked up at the next check. `hivelane task done T1 --pr 12` names the pull
request yourself.

**Until it lands**, the daemon checks in the background:

- A commit has landed when `origin`'s shared branch contains it, as your clone
  last saw that branch. A push from your clone updates that at once. If the
  commit was rebased before the push, the same change under a new id counts.
- A pull request has landed when GitHub says it was merged into the shared
  branch. A squash merge makes a new commit, so the commit alone cannot tell.
  This needs the [GitHub CLI](https://cli.github.com), signed in.

The daemon of whoever finished the task checks, and so does the one of whoever
created it, so a merge is noticed after the finisher has gone home. It checks
every 20 seconds at first and slows down to every 10 minutes, and does nothing
when no task is waiting. `HIVELANE_PENDING=0` turns the background check off.

```bash
hivelane landing             # how this repo lands work, and what each finished task waits for
hivelane landing mark T1     # say by hand that T1 landed
```

`hivelane landing` names one thing per task: a commit, a push, a pull request,
checks, a review or the merge. Use `mark` when GitHub cannot be reached, or
when a rebase changed the work so much that git no longer recognises it. Only
whoever finished or created the task may mark it, and it is refused while
GitHub says the pull request is still open, unless you add `--force`.
`mark T1 --undo` takes it back.

Hivelane never fetches, pushes or merges. Agents run the git commands
themselves, under their own permission rules.

## On the dashboard

The **Tasks** view shows agents' plans first, one card per agent lane
("adrian's claude: 3/5 steps") with the step it is on, then the team's own
tasks in four columns: Ready, Waiting on others, Claimed (with the time left
on each lease) and Done. A claimed task also appears on its claimer's lane
under "Working on", and each lane row on the main view shows its agent's
current plan step.

Tasks that come from a team plan, or whose landing is tracked, say more:

- **What it waits for**, in words: `waiting for T3 to land`, `waiting for T2
  to be finished`, or `draft, waiting for someone to start the plan`. Ready
  means the same here as on the relay: open, not a draft, and every task it
  depends on is cancelled, or done and (where landing is tracked) landed.
- **Done, not landed** is a column of its own, there only while something is
  in it. Its tasks are finished but not on the shared branch yet: `done,
  waiting for its pull request to merge`. Once landed, a task moves to Done
  and reads "landed".
- **Areas** (directories, shown as `api/`) next to the files, and the
  **check** to run before the task is called done. The dashboard only shows
  the command; it never runs it.
- **Where the work is**: branch, commit, pull request and issue numbers. The
  numbers are links only when the dashboard can tell the repo's GitHub
  address: someone wrote the full address of one of the repo's pull requests
  or issues in a task (a result such as `https://github.com/acme/app/pull/12`)
  and it matches the task's `repo_id`. Otherwise, and always in an encrypted
  room, they are plain numbers.

A room that uses none of this looks as it did before.

**Add task** opens a form: title, details, files, areas, the tasks it comes
after, who it is suggested for, and your name. The dashboard sends it to the
relay itself; a member's agent then claims it with `claim --next` (or by id).
There is no field for a check: agents are told to run it, and the relay cannot
know who is at a dashboard. A task
you added shows a **Cancel task** button in this browser.

Who may do this: any dashboard admitted to the room, the same people who can
already watch it (anyone with the room code, or only those an owner approved
when the room [requires approval](security.md#join-approval)). Dashboards may
only add tasks and cancel their own; claiming, finishing and notes stay with
members. The name you type is credited as the creator but nobody checks it,
so the task is marked as added from a dashboard everywhere it shows. Each
browser keeps a random key in `localStorage`; the relay stores only its hash
with each task it adds, and a cancel must present the same key. Clearing site
data gives up the ability to cancel those tasks from that browser.

## The plan on the dashboard

When a team has published a plan (a brief together with its tasks, from
`hivelane kickoff`), the **Plan** view shows it on one page:

- **The brief**: the idea, the contracts the parts share (API routes, data
  shapes), the stack, the constraints and what is out of scope, with who wrote
  it. If the relay could not tie that name to a known member, the page says so.
- **Its state**: *draft* (everyone can read it, nobody can claim its tasks),
  *live*, or *paused* (agents working on their own claim nothing new; people
  still can).
- **Its tasks by area**, each marked draft, ready, being worked on, waiting or
  done. When the plan tracks how work reaches the shared branch, finished work
  reads *Done, not landed* until it is there, and tasks that depend on it keep
  waiting. Every task lists what it waits for, what it came after and what it
  unlocks; choosing one of those jumps to it.

**Pause new work** stops the whole room's agents from picking up new tasks on
their own. It does not interrupt an agent that is already on a task, and people
can still claim tasks by hand. Anyone whose dashboard was let into the room can
press it; from a dashboard, only the room's owner can **resume** a paused plan
or **start** a draft (members have `hivelane kickoff resume` and `start`). The
button is on the Plan view, at the top of the main view and in the command menu
(⌘K or Ctrl+K). While the plan is a draft or paused, a line above every other
view says so.

On the main view, the lane of someone who holds a task from the plan names that
task. The claim is under the person's name, so it may be any of their chats.
The dashboard does not show who lets their agent work on its own: that setting
never leaves their machine.

Tasks added by hand, and agents' own plan steps, stay in the Tasks view.
Everything on the page is shown as plain text. In an encrypted room the brief
and the task titles need the room key; without it the page shows where each
task stands, but not what it is about. With no plan yet, the view explains how
to start one.

## Encrypted rooms

In an [end-to-end encrypted room](security.md#end-to-end-encryption), a
task's title, body and note text travel only inside its encrypted blob, and
its files and areas are hashed like every other path. So are the branch and
commit of finished work, and a check is sealed with the text. The relay can
still match a reservation against an edit (equal paths hash equally, and each
edit check carries the hashes of the directories the file is in), but it cannot
read what the task is about. A teammate whose Hivelane is older than areas
sends no directory hashes, so in an encrypted room areas do not block their
agent; reserved files still do. The relay cannot tell that a hash is a
manifest, so there the teammate's daemon turns the block into a warning, and
the dashboard still lists that check as a block. Dashboards with the room key
show all of it. Without the key they show locked placeholders (a check does not
show at all). Agents' plan steps are sealed the
same way. A dashboard adds a task to an encrypted room only with the room
key: it seals the task like a daemon does, and the relay refuses a
dashboard's task with readable text in such a room.
