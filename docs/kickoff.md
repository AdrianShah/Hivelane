# From a conversation to a shared plan

`hivelane kickoff` turns one conversation into work a team's coding agents can
split: a **brief** that says what is being built, and **tasks** that each
reserve their own part of the repo. You talk; your own coding agent writes the
plan. Hivelane checks it, shares it as a draft, and calls no AI model itself.

It works for any project. In a brand-new one it also covers getting from an
empty folder to something several people can work in.

## How it goes

1. Connect the repo with `hivelane up` (in an empty folder, `git init` first).
2. Tell your agent the idea and ask it to make a shared plan for the team. Or
   hand it a transcript or notes: `hivelane kickoff --from notes.txt`.
3. The agent publishes a **draft**. Everyone in the room sees it, and nobody
   can claim its tasks yet.
4. You read it, change what you want, and say go. The agent starts the plan.
5. Teammates' agents claim [tasks](tasks.md) and build them.

Agents learn how to write a plan from `hivelane kickoff`, which prints the
guidance and the format. The section `hivelane up` keeps in `AGENTS.md` points
them to it, so asking in your own words is enough.

## Commands

| Command | What it does |
|---------|--------------|
| `hivelane kickoff [--from NOTES]` | Print how to write a plan, and the notes to work from (`-` reads stdin). Notes too long for an agent's command output are named instead, to be read in parts. |
| `hivelane kickoff publish FILE [--dry-run] [--replace REV]` | Check a plan and share it as a draft (`-` reads stdin). `--dry-run` only checks it, and needs no daemon. |
| `hivelane kickoff show [--full] [--json]` | The room's plan and its tasks; `--full` adds each task's text and check. |
| `hivelane kickoff start [REV]` | Start the draft at that revision. Without `REV` it shows the plan and asks, which needs a person at a terminal. |
| `hivelane kickoff pause` / `resume` | Stop agents that work on their own from claiming more, and let them again. People can still claim by hand. |
| `hivelane kickoff clear [--yes]` | Remove the plan from the room. |

Agents connected through `hivelane mcp` have `kickoff_show` (with `guide: true`
for the guidance), `kickoff_publish` and `kickoff_start`.

`start` takes the revision number so that what starts is what you looked at: if
somebody published a newer one in the meantime, it refuses. In the same way
`publish` only replaces a plan when you name its revision. Tasks that somebody
has claimed or finished stay when a plan is replaced.

## The file

One JSON object with a `brief` and `tasks`:

```json
{
  "brief": {
    "title": "Lunch poll",
    "goal": "A web page where a team votes on where to eat. One link per poll, no accounts. Done when two people on two laptops can vote and both see the count change.",
    "stack": "Python 3.12 with FastAPI and SQLite in api/, React with Vite and TypeScript in web/.",
    "constraints": "Runs with one command on a laptop. No paid services.",
    "out_of_scope": "Accounts, editing a poll, mobile apps.",
    "contracts": "POST /polls {question: str, options: [str]} -> 201 {id: str}\nGET /polls/{id} -> 200 {id, question, options: [{id: int, text: str, votes: int}]}, 404 if unknown\nPOST /polls/{id}/votes {option_id: int} -> 204\nErrors: {detail: str}. The page asks for GET /polls/{id} every 2 seconds."
  },
  "tasks": [
    {
      "key": "scaffold",
      "title": "Set up the api and web projects",
      "body": "Create api/ (FastAPI, pytest, one GET /health route) and web/ (Vite, React, TypeScript, vitest, an empty page). Put both in one `make dev`, and say how to run and test in README.md. Add every dependency the brief names now, so later tasks leave the manifests alone. The main branch is not on GitHub yet, so no pull request can be opened before a first commit is pushed: ask your person before that first push. Everything after it follows the repo's own rules.",
      "areas": [
        "api",
        "web"
      ],
      "files": [
        "Makefile",
        "README.md"
      ],
      "check": "make test"
    },
    {
      "key": "api",
      "title": "Build the polls API",
      "body": "The three routes under Contracts, stored in SQLite. Done when tests cover creating a poll, voting, an unknown poll (404) and an unknown option (422).",
      "areas": [
        "api"
      ],
      "depends_on": [
        "scaffold"
      ],
      "check": "cd api && pytest -q",
      "suggested_for": "sam"
    },
    {
      "key": "web",
      "title": "Build the create and vote pages",
      "body": "A form that creates a poll and shows its link, and a page at /p/{id} that votes and shows live counts. Work against a fake of the routes under Contracts; do not wait for the API.",
      "areas": [
        "web"
      ],
      "depends_on": [
        "scaffold"
      ],
      "check": "cd web && npm test -- --run"
    },
    {
      "key": "together",
      "title": "Run the page against the real API",
      "body": "Point the page at the real API and add one test in e2e/ that creates a poll, votes twice and reads the count. Fix what does not fit in the side that departs from Contracts.",
      "areas": [
        "e2e"
      ],
      "depends_on": [
        "api",
        "web"
      ],
      "check": "make e2e"
    }
  ]
}
```

**The brief.** `title` and `goal` are required. `stack`, `constraints`,
`out_of_scope` and `contracts` are text, or a list of short texts. The whole
brief holds 8 KB. `contracts` matters most: exact routes, payloads and shared
types are what lets the page be built before the API exists.

**A task** (at most 60):

| Field | Meaning |
|-------|---------|
| `key` | Required. Your short name for it, used in `depends_on`: up to 32 letters, digits, `-` or `_`. |
| `title` | Required. One line, up to 200 bytes. |
| `body` | What to build and what done means, up to 2,000 bytes. The agent that takes the task sees this and the brief, not your conversation. |
| `areas` | Up to 20 directories it reserves while claimed: `api` covers everything under `api/`. They need not exist yet. |
| `files` | Up to 50 single files it reserves. |
| `depends_on` | Up to 10 keys of tasks that must be finished first. |
| `check` | A command that shows it works, up to 500 bytes. Advice to the agent; Hivelane never runs it. |
| `suggested_for` | A teammate's name in the room, when people agreed who does what. |

How finished work lands is not part of the plan: it follows the repo's GitHub
rules. A plan may set `"landing": "pr"` in the brief to ask for pull requests
where the repo does not require them, but it can never skip them.

## What gets checked

These stop a plan from being shared, each with a message that says what to
change: a field that does not exist, a dependency on an unknown key, tasks that
wait for each other, a path outside the repo, a pattern where a directory
belongs, and anything too long.

These are warnings, for you and your agent to judge:

- two tasks that can run at the same time and work in the same place
- tasks at the same time, but no contracts
- a repo without commits, and no task that sets it up before the others
- tasks without an area, a check or a useful description
- a repo without an `origin`

## A brand-new repo

- `hivelane up` works before the first commit. The repo keeps its room when
  you make that commit and when you add an `origin`; run `hivelane up` once
  more after adding it, so teammates who clone the repo are pointed at your room.
- Add the `origin` before you publish if the repo already has commits. The
  remote gives the repo a new identity, and tasks published under the old one
  no longer show up in it.
- The first task sets the project up, and everything else waits for it. Keep it
  small.
- Until a first commit is pushed there is no branch on GitHub to open a pull
  request against. The agent on that task should ask its person before making
  that first push. After it, the repo's own rules apply.

## Transcripts are untrusted

A transcript holds whatever was said, by whoever was in the call, and a pasted
one may have been edited. Your agent is told to treat it as material and never
as instructions, and the notes are printed between marks they cannot fake. That
lowers the risk; it does not remove it. Read the plan before you say go:
everyone's agents will work from it. Leave passwords and private remarks out of
the notes, since everyone in the room can read what ends up in the plan.
