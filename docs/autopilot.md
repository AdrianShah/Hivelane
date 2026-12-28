# Autopilot

Autopilot lets your agent carry on by itself. When it finishes its turn, it
takes the next task of the team's plan instead of waiting for you to say "go
on". It works on [room tasks](tasks.md) published with a brief, and it is off
until you turn it on, for yourself, in one room.

Hivelane does not run an agent. It answers the hook your agent already calls
when it is about to stop, and the agent goes on under its own rules. Being
handed a task approves nothing: every permission prompt you would see without
autopilot, you still see.

## What happens at the end of a turn

1. **The chat still holds a task.** The agent is reminded once to finish it,
   post where it stands or hand it back. The next time, it may stop, and you
   get a desktop notification.
2. **A task is ready.** Hivelane claims it for that chat and hands it over:
   the task's text, the parts of the brief's contracts closest to it, what to
   pull first and how this repo lands work. Tasks suggested for you come
   first, then those suggested for nobody, then the rest, oldest first.
3. **Tasks wait for other work to land.** The hook waits as long as it can (up
   to a minute, less in some agents) and picks a task up if one becomes ready.
   Then the agent stops and you get a notification.
4. **Nothing is left.** The agent stops, and you are told if it had been
   working through the plan.

A task is ready when it is open, the plan has been started, and everything it
depends on is cancelled or available: done, and landed if the plan tracks
landing.

This applies to every chat you have open in the repo, so a chat you only asked
a question may also take a task when it has answered. Turn autopilot off, or
pause the plan on the dashboard, when you do not want that.

## Which tasks it may take

All of these must hold, and they are checked on your machine:

- you turned autopilot on for this room;
- the plan is live, not a draft and not paused, and its brief is the one you
  approved;
- you approved the task's exact text, **or** its author is a teammate you
  [trust at `full`](negotiation.md#trust-and-approval) whose name the relay
  binds. Tasks from a dashboard or imported from GitHub always need your
  approval, whoever they say they are from. So do tasks added under your own
  name, which may be another agent's.

The text is checked before the claim and again on the copy that comes back
with it. If it changed in between, the task is given back and the next one is
tried. The agent is not shown the task's notes or the results of earlier tasks,
since you did not approve those.

## Brakes

- **Limits per run**, on tasks and minutes. You choose them when you turn
  autopilot on. A run starts over when you type a prompt yourself.
- **Two tasks given up in a row** end the run.
- **Off and pause.** `hivelane autopilot off` stops your own agents, and
  pausing the plan stops everyone's. A task being claimed at that moment is
  given back. An agent in the middle of a task finishes its turn.
- **One task, one chat.** Two of your chats never work on the same task, a
  chat never gets back a task it gave up, and subagents never take one.

If something goes wrong (the daemon or the relay is away, or an answer is
late), the agent stops as it would without autopilot.

## How long a task stays claimed

A claim lasts 30 minutes and is renewed while the chat is working, up to the
run's time limit. A chat that goes quiet stops renewing, so its task becomes
free for others. If a chat shows no sign of having received a task within 5
minutes, the task is given back, because some agents drop a hook's answer when
you interrupt them.

## Limits

- Hivelane cannot wake a chat that has already stopped. After a notification
  that work is ready or approved, prompt the agent yourself.
- A task you or your agent claimed by hand (`hivelane task claim`) does not say
  which chat holds it. Autopilot leaves it alone, and may hand that chat
  another task.
- Restarting the daemon forgets which tasks a chat has already given up and how
  far its run was.

## Approving what your agents may do on their own

Autopilot is off until you turn it on, for yourself, in one room at a time.
Turning it on lets text that teammates wrote direct your agents without you
looking at each task, so you read it first:

```text
hivelane autopilot on            # read the plan, choose limits, type a code
hivelane autopilot approve       # the same for tasks added since
hivelane autopilot approve T7    # one task by its ID
hivelane autopilot status        # on or off, the limits, and what waits for you
hivelane autopilot off           # stop, in this repo's room (--all: everywhere)
```

`on` prints the room's brief and every open task in full, asks for a limit on
each run (10 tasks and 120 minutes unless you choose otherwise, at most 100
tasks and 24 hours) and then for a random code. Approving a plan does not
approve commands: your agents' own permission prompts apply as always.

An agent asks for its next task from a hook that runs when it finishes a turn.
That hook is separate from the ones `hivelane up` installs, so `on` adds it to your own user-level settings, where it covers all
your repos. It names the files before it asks for the code, and changes nothing
if you do not type it. Codex then asks you to review the new hook (`/hooks`)
before it runs. `off` removes the hook again once autopilot is on in no room.

### What an approval covers

- **The text you were shown, nothing else.** Hivelane stores a SHA-256 digest
  of the brief and of each task (title, body, files, areas, check and how it
  lands). Task
  ids and revision numbers come from the relay and are not relied on. If a
  task is edited, even while you are reading it, it has a different digest and
  waits for you again. If the brief changes, nothing runs until you run
  `hivelane autopilot on` again.
- **Tasks added later wait** for `hivelane autopilot approve`, unless their
  author is a teammate you trust at `full` and the relay
  [binds their name](negotiation.md#trust-needs-a-bound-name). `on` lists who
  that is.
- **Tasks no member wrote need their ID.** Anyone who can open the dashboard
  can add a task under any name, and anyone can open an issue on a public
  repo. Tasks from a dashboard or from `hivelane task import-github` are left
  out of `on` and of a plain `approve`. `hivelane autopilot approve ID` shows
  one with a note of where it came from.
- **Text you could not have read is refused.** Teammates' text is printed
  behind a `|` margin, so it cannot pass for Hivelane's own words. Hidden,
  control and text-direction characters are shown as `<U+202E>`, and a task
  holding any cannot be approved (joiners inside emoji and scripts that need
  them are fine). The same goes for an encrypted task this machine cannot
  open.

Approvals live in your personal config only (`~/.hivelane/config.toml`, table
`autopilot`), readable by you alone. An `autopilot` key in the committed
`.hivelane.toml` is an error: a repository cannot turn it on for you. An
approval ends after 90 days, and Hivelane keeps the 8 newest rooms and up to
250 tasks in each.

### Why your agent can't approve for you

- No MCP tool approves a plan, and no daemon endpoint does. Tests check both.
- `on` and `approve` need a terminal on both ends and the code typed back.
  Without a terminal they print none of the plan.
- Some agents can run commands on a terminal of their own, so the commands
  also refuse a shell that an agent has marked as its own (`AI_AGENT`,
  `CLAUDECODE`, `CODEX_CI`, `CODEX_SANDBOX`, `CURSOR_AGENT` or `GEMINI_CLI`
  is set). If you see that refusal yourself, open a terminal outside the
  agent.
- `off` and `status` work anywhere. Your agent may stop autopilot, not start
  it.

The limit is the same as for
[trust](negotiation.md#why-your-agent-cant-approve-for-you): an agent that can
run any program as you, outside a sandbox, can clear those variables and fake
a terminal, or edit your personal config. Its own permission prompts and
sandbox are what stop that.
