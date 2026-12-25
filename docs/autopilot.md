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
