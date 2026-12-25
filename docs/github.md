# GitHub issues mirror

A room's [task list](tasks.md) can also show up as GitHub issues, so someone
who only opens GitHub can follow along. Each task gets one issue labelled
`hivelane`, which changes as the task does.

It goes **one way**, from Hivelane to GitHub. The room stays the source of
truth: edits, comments and closing an issue on GitHub never reach the team's
agents, and an edited issue is overwritten the next time its task changes. (To
bring existing issues in, use [`hivelane task import-github`](tasks.md#from-the-shell).)

It is off until a person turns it on, on one machine, for one repo.

## Turn it on

You need the [GitHub CLI](https://cli.github.com) signed in (`gh auth login`)
with write access to the repo, and a running daemon (`hivelane up`).

```bash
hivelane github mirror on
hivelane github mirror status
hivelane github mirror sync      # publish now instead of within 15 seconds
hivelane github mirror off
```

`on` shows which GitHub repo it found and who will be able to read the tasks,
then asks you to type a code. **On a public repo, turning it on makes the
room's plan public.** It needs you at a terminal, so an agent's shell cannot
turn it on for you.

The choice is kept in your personal config (`~/.hivelane/config.toml`, table
`github_mirror`), for this relay, room and repo. A `github_mirror` key in the
committed `.hivelane.toml` is an error: a repository cannot decide to publish
with your login. If the repo later becomes more public than it was when you
agreed, is replaced by another repo of the same name, is archived, or turns
issues off, the mirror stops and `status` says why.

`off` works at once, also without a daemon. It leaves the issues as they are.

## What is published

| Task | Issue |
|------|-------|
| open | open |
| claimed | open, "In progress" |
| done, but not on the shared branch yet | open, "Finished, not on the shared branch yet" |
| done, or landed | closed as completed |
| cancelled | closed as not planned |

An issue holds the task's title, body, areas, status and, when there is one, a
link to its pull request. That covers **every** task on the room's list,
whoever added it, including from a dashboard, and the issues are opened by
you.

Not published: drafts of a plan nobody has started, the steps of agents' own
plans, tasks that ended before the mirror saw them, and of any task its files,
notes, branch, check command, prompts, and who created or claimed it.

Before anything is sent:

- likely secrets are [redacted](security.md), even if the repo sets
  `redact = false`, along with your `redact_patterns`;
- invite links, relay links, room codes and Hivelane secrets this machine
  knows are removed. If your room code is an ordinary word, that word is
  removed wherever it stands alone;
- paths outside the repo (`/Users/...`, `~/...`, `C:\...`, `../...`) are
  removed;
- the body is put in a code block and the title is broken up with invisible
  spaces, so a teammate's `@name`, `closes #12`, issue links or images notify
  nobody, close nothing and load nothing.

Recognising secrets is a safety net, not a guarantee. Do not turn this on for a
public repo if tasks discuss things the public should not read.

**Encrypted rooms** are never mirrored. Issues would publish in plain text what
the room keeps even from its relay.

## Tasks that already have an issue

A task from `import-github` keeps its issue. Someone else wrote that issue, so
the mirror does not edit or close it: it adds one comment with the task's
status, and edits that comment from then on. The same goes for an issue number
a member linked to a task by hand.

`import-github` skips issues the mirror made. If someone deletes a mirrored
issue on GitHub, it is not made again.

## One machine, and no duplicates

One machine mirrors a repo. It claims the repo by creating a label named
`hivelane-mirror`; GitHub allows only one label of a name, so of two people who
turn the mirror on at once, one is told that the other already runs it. The
label's description shows a random id and the GitHub login. The claim is
checked again before each new issue.

If that machine is gone for good, `hivelane github mirror on --take-over`
replaces it. It waits a minute before creating anything, so that a request the
other machine was still making cannot lead to a second issue.

Each issue starts with a hidden comment that identifies its task. If the daemon
stops, or GitHub's answer gets lost, right after an issue was made, the mirror
looks through the labelled issues and finds it. When it cannot read that list
completely, it creates nothing and `status` says so.

## Pace

Writes are at least 1.5 seconds apart and at most 300 an hour. When GitHub asks
to slow down, or cannot be reached, the mirror waits as long as GitHub says,
or a minute and then longer each time, up to an hour. All of it happens in the
background: agents' edits never wait for GitHub.

The daemon needs to find `gh` and its sign-in. If you sign in only through a
`GH_TOKEN` variable in your shell, a daemon started at login does not have it:
use `gh auth login`.
