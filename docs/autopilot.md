# Autopilot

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
For Claude Code and Codex that hook is separate from the ones `hivelane up`
installs, so `on` adds it to your own user-level settings, where it covers all
your repos. It names the files before it asks for the code, and changes nothing
if you do not type it. Codex then asks you to review the new hook (`/hooks`)
before it runs. `off` removes the hook again once autopilot is on in no room.

### What an approval covers

- **The text you were shown, nothing else.** Hivelane stores a SHA-256 digest
  of the brief and of each task (title, body, files, areas and check). Task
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
