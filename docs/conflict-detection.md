# Conflict detection

How the relay decides whether an agent's pending edit is `allow`, `warn` or
`block`, how the dashboard shows it, and how we measure whether it is any good.

## Inputs

Each daemon sends, per changed file, the touched **symbols** (function/class
names; `<imports>` marks an import-block edit) and 1-based **line ranges**,
plus the git **branch** and an opaque **repo_id**. Before an edit the daemon
calls `check_edit` with the same fields. Agents may also declare a **plan**
(`plan_update`: summary, files, symbols, expiry) and an **intent** (the current
prompt).

With each set of line ranges the daemon also sends a **version**: a
fingerprint of the file content those line numbers count (the current content
on an edit check, the new content on an edit). Line numbers are only compared
between equal versions. Two checkouts of a repo hold different versions of a
file as soon as one agent edits it, and after an agent adds lines, the same
number points at different code in the other copy. Across versions, symbols
decide on their own.

A Claude Code `Write` (a whole-file rewrite) is predicted by diffing the new
content against the current file, so it is judged by the definitions it
actually changes, not as touching every function. A pure insertion claims no
existing definition.

Older clients send none of the new fields; the relay then falls back to the
file-level decision it always made.

## Scopes

Every warn/block decision carries a `scope` telling the user why it fired.

| scope    | dashboard label                     | meaning                                         |
|----------|-------------------------------------|-------------------------------------------------|
| `symbol` | same function / different function  | judged by symbol overlap                        |
| `lines`  | nearby lines / distant lines        | judged by line-range proximity (no symbols)     |
| `file`   | same file                           | file-level only (legacy, or always-warn file)   |
| `plan`   | planned                             | a peer's active plan lists this file/symbol     |
| `branch` | other branch                        | peer edited the same file on a different branch |
| `intent` | intent                              | a peer's current prompt mentions this file      |
| `task`   | reserved by task                    | a claimed room task reserves this file, or a directory it is in |
| `pending`| unpushed work                       | a peer changed this file and has not pushed yet |

## Decision table

Evaluated per recent peer touch of the same file in the same repo (warn
window), first match wins. "Hard" means `block` if the part of the touch that
matched (the shared symbol, the nearby line range, or for file scope the
latest batch) is inside the block window, else `warn`.

A peer's touch of a file is the **union of its batches** inside the window,
not just its latest one: each symbol and line range keeps the time it was last
edited. So if alice edited `foo` 6 s ago and `bar` 1 s ago, an edit to `foo`
is still blocked (judged by `foo`'s age), and symbols older than the warn
window drop out. A batch with no symbols (or no ranges) resets that part to
unknown, and the file is judged whole until symbols arrive again.

| situation                                               | decision | scope    |
|---------------------------------------------------------|----------|----------|
| peer is on a different (known) branch                   | warn, "conflict at merge" | `branch` |
| both sides have symbols and they intersect              | hard     | `symbol` |
| both only share `<module>` (top-level code), lines within 10 | hard | `lines` |
| both only share `<module>`, further apart                | warn     | `lines`  |
| symbols on both sides, disjoint, always-warn file       | hard     | `file`   |
| both only share `<imports>`, same version, lines literally overlap | hard | `lines` |
| both only share `<imports>`                             | warn, "also adding imports" | `symbol` |
| symbols on both sides, disjoint, but line ranges literally overlap (same version) | hard | `lines` |
| symbols on both sides, disjoint                          | warn, "different function" | `symbol` |
| line ranges on both sides within 10 lines               | hard     | `lines`  |
| line ranges on both sides, further apart                | warn     | `lines`  |
| no symbols/ranges (legacy)                              | hard     | `file`   |
| no peer touch, but someone else has unpushed changes to the file (to a requested symbol, when both sides name symbols) | warn | `pending` |
| no peer touch, but a peer's active plan names the file (or, for a plan naming no files, a requested symbol) | warn | `plan` |
| no peer touch, but a peer's intent mentions the file    | warn     | `intent` |

Always-warn files (`package.json`, `pyproject.toml`, `requirements*.txt`,
`*.lock`, `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`,
`bun.lockb`, `go.mod`, `go.sum`, `Cargo.toml`, `tsconfig*.json`, `.env*`, `Dockerfile`,
`.github/**/*.yml`) are never cleared by disjoint symbols. Two agents both
adding imports are separate edits (a warning), unless they change literally
the same import lines of the same version. One agent's new import line never
blocks a teammate editing an unrelated function in the same file.

**Checks in flight.** A peer's edit is only known once its activity arrives
(within a batch, about 1.5 s). So that two agents asking about the same
function in that gap are not both let through, every passed edit check
stands in for its edit: the relay judges later checks against the functions
it predicted until that member's activity for the file arrives (at most 30 s,
or until the member leaves). Pending checks never raise conflict alerts.

Plans: a plan's symbols belong to its files. `main` in a plan for
`api/server.py` says nothing about `cli/tool.py`, so plan symbols are matched
only when the plan lists no files, and `<imports>` never matches across files
in plan logic (edit checks or `plan_conflicts`).

Note: symbols are checked before line ranges, so two edits in *different*
functions whose ranges are within 10 lines get "different function" (warn),
not "nearby lines" (block). See benchmark results below.

**What the agent reads.** Every word added to an agent's context is paid for
again on each later step. A warning that asks nothing of the agent (a teammate
in another part of the file) is one short line for the model, once per session,
file and teammate in half an hour; the person's card in the chat keeps the full
sentence every time. Blocks and warnings that ask for care are never shortened
or skipped.

## Shell commands

An edit tool names the file it changes; a shell command does not. Agents run
shell commands constantly (`sed -i`, `mv`, a formatter, a codegen script), so
every adapter hooks the agent's shell tool too (Claude Code and Codex `Bash`,
Gemini CLI `run_shell_command`, Cursor `Shell` through `preToolUse` /
`postToolUse`) and sends two local events around each command:

**Before (`pre_shell`).** The hook parses the command with a small,
conservative parser (`hivelane/shell_parse.py`, standard library only) for
likely write targets:

| Recognised | Targets |
|------------|---------|
| `>`, `>>`, `&>`, `>\|`, `<>`, `tee` | the file written |
| `sed -i`, `perl -i` (GNU and BSD spellings) | the files edited in place |
| `mv`, `cp`, `rm`, `touch`, `unlink` | sources and destination (`mv`), destination (`cp`), the paths (`rm`, `touch`); `dir/name` when the destination is a directory |
| `git checkout [<tree>] -- <path>`, `git restore`, `git rm`, `git mv` | the paths (not `--staged`-only restores, not `rm --cached`) |
| `git apply <patch>` | the paths in the patch file (not `--check`, `--stat`, `--cached`) |
| `prettier --write`, `black`, `ruff --fix` / `ruff check --fix` / `ruff format`, `eslint --fix`, `gofmt -w` | the file arguments (not `--check` / `--diff`); `cargo fmt` names none |

It follows `cmd1 && cmd2`, `;`, pipes, `( ... )`, `cd dir && ...`,
`bash -c "..."`, heredocs, and common wrappers (`sudo`, `env`, `time`,
`timeout`, `xargs`, `npx`, `pnpm exec`, `uv run`, `python -m`, ...). A word it
cannot know before the command runs (`$VAR`, `$(...)`, backticks, globs) is
never guessed at, an unknown command has no targets, and the parser never
raises: anything it cannot handle reads as "no targets". Commands it knows are
read-only (`ls`, `cat`, `grep`, `rg`, `git status`, `git diff`, `find` without
`-delete` / `-exec`, ... with no redirection into a file) send no shell
event. One that reads or searches files is reported as a read to
[shared exploration](exploration.md) instead, which the daemon answers from
memory.

The daemon then, concurrently:

- edit-checks each target inside the repo (not ignored, not a directory, at
  most 20) exactly like a `pre_edit`, and the strictest answer decides;
- takes a cheap snapshot of the work tree (`hivelane/shell_watch.py`):
  `git status --porcelain=v2` (untracked files included; at most 0.8 s and
  2 MB of output, 5,000 entries), size and mtime of every dirty file and
  every target (at most 2,000), and the text of the small ones (at most 100
  files, 2 MB in all).

Because the targets are a guess, a shell check **warns rather than blocks**
by default: the agent hears who is in the file and decides. `shell_edits` in
`.hivelane.toml` (or the personal config) sets it per repo:

| `shell_edits` | Before the command | After the command |
|---------------|--------------------|-------------------|
| `"warn"` (default) | check targets; a block becomes a warn | report changes |
| `"block"` | check targets; a block blocks | report changes |
| `"observe"` | no check | report changes |
| `"off"` | nothing | nothing |

**After (`post_shell`).** The daemon answers at once, so the agent is not
kept waiting, and then takes a second snapshot off the hook's path (3 s at
most) and compares the two. A file the first snapshot knew changed when its
size or mtime differs or it appeared or vanished; a file git newly calls
dirty changed when its mtime is not older than the first snapshot (so `git
reset`, which only moves the index, reports nothing). With either status cut
short, only files both snapshots saw count, so a bounded status never reads as
"everything changed". Each changed file (at most 50 per command) is reported
as a `post_edit` from that agent's lane, so the room sees it like any other
edit: the diff against the text kept in the first snapshot, or against `HEAD`
for a file that was clean (an empty file for one the command created), and
the definitions it touched. Files an edit tool reported in the meantime are
left out. A `post_shell` with no snapshot (the daemon restarted, the
`pre_shell` was skipped) reports nothing.

Nothing new crosses the wire: the checks are ordinary `edit_check`s and the
reports ordinary `activity`, so e2e rooms hash and seal them as usual. The
command line and its output never leave the machine (the hook does not even
read the output).

Only regular files whose real path stays inside the repo are read: a symlink
(say one a command points at `~/.netrc`) is never followed, so its target's
text is neither kept in a snapshot nor sent.

Limits: changes to binary or oversized files are not reported; a command run
in the background (Claude Code's `run_in_background`) is compared when the
agent's tool call returns, so later writes are missed; two commands running at
once in one work tree may each report the other's changes; Gemini CLI sends no
call id, so its two events pair by the command text.

## Unpushed work

For rehearsing the merge itself (textual conflicts and an optional check
command, before anyone pushes), see [ghost merge](ghost-merge.md).


Touches answer "who is typing now" and are forgotten after the warn window
(60 s by default). That misses the slow collision: ada edits the header,
leaves the change uncommitted or unpushed, and ten minutes later raj's agent
edits the same code. Nobody is typing at the same time, and git reports the
conflict at the next pull. So each daemon also reports its user's **pending
work** per repo (`pending_changes`, built by `hivelane/pending.py`):

* uncommitted working-tree changes (`git status`, untracked files included),
  plus the files of commits ahead of the branch's upstream; with no upstream,
  ahead of the merge-base with the default remote branch (`origin/HEAD`,
  `origin/main`, `origin/master`). A repo with no remote reports only its
  uncommitted files;
* where affordable, the definitions each file's unpushed hunks touch (one
  `git diff -U0` against the merge-base, the same symbol extraction as edits,
  cached per file version, at most 60 files parsed per scan); the rest are
  sent as whole files;
* `since` per file: its oldest unpushed commit, or when the daemon first saw
  it changed (its mtime on first sight).

The daemon scans every 45 s and 5 s after an edit, with timeouts on every git
call, at most 200 files, and the files your `.hivelane.toml` ignores left
out. It sends a report only when the set changed (and unchanged every 10
minutes as a refresh). Only the repo's main connection reports: your agent
lanes share your working tree. `HIVELANE_PENDING=0` turns it off.

The relay keeps the latest report per member and repo for as long as it is
true: each report replaces the last, an empty one (everything pushed) clears
it. When a member disconnects, its last report is **kept with its age and
marked offline** for 4 hours (`HIVELANE_PENDING_OFFLINE_SECONDS`), because
closing a laptop does not push anything; a report from it again replaces the
record. Nothing is persisted across a relay restart: daemons re-report within
a minute of reconnecting. Reports are bounded per member (8 repos), per room
(256 reports, `HIVELANE_MAX_PENDING_REPORTS_PER_ROOM`) and in bytes per room
(16 MiB, `HIVELANE_MAX_PENDING_BYTES_PER_ROOM`), oldest dropped first; see
[payload caps](security.md#payload-caps-and-quotas).

On an edit check, another person's pending report for the same file in the
same repo gives a **warn** with scope `pending`, never a block:
`ada has unpushed changes to web/Header.tsx (renderNav) from 25 min ago; pull
or coordinate first`. If both sides name symbols, only shared ones count
(always-warn files count whatever changed). On a different known branch the
reason says it will conflict at merge instead. "Another person" excludes your
own names: the requester, its chat's lanes (`same_chat`) and every name its
daemon speaks under (`own_names`, the same exemption room tasks use), so
`ada-claude` is never warned about `ada`'s working tree.

Live touches keep precedence: a block, a task reservation or a live warn
decides the check, and pending peers then only ride along in `others`
(`kind: "pending"`). The pending check comes before plans and intents.

The same reports drive [merge order advice](merge-order.md) (`hivelane
order`): with each file the daemon also sends the merge-base lines its hunks
replace and the merge-base commit, so two reports against the same commit can
be compared line by line when deciding who should land first.

**Pull hint.** Each scan also notes when the upstream branch has commits the
local branch does not (`git rev-list HEAD..upstream`) and which files they
change. An edit check for one of those files gets a one-time note: "origin/main
has 2 commits you have not pulled that change app.py; pull (or rebase) before
editing it". The daemon never fetches (that needs the network and your
credentials), so this only sees what your last fetch, or your IDE's
autofetch, brought in.

## Changed signatures

The daemon remembers, for an hour, functions and methods whose parameters
changed in a local edit or in a teammate's diff (Python, JS/TS functions, Java
and C#), and adds a note to the edit check of a file that depends on one:

- the file calls it and imports the file that defines it (Java: is in the same
  package, or imports the class or its package);
- the file has a class that extends or implements the one whose method changed,
  under the same import rule. "you're editing `Dog`, which inherits
  `Animal.eat` (zoo/Animal.java), whose signature sam changed 2 min ago";
- in the changed file itself, a teammate changed the parent and this edit is
  inside the child class.

A renamed parameter (Java, C#) or one more overload breaks no caller and is not
reported. The note never blocks, is given once per session and change, and
replaces "safe to proceed" in what the agent reads. It looks at the one file
being edited, so a grandchild class or a call through an interface is missed.

## Symbol names

Symbols are compared by exact string, so every daemon must name the same
definition the same way. `hivelane/symbols.py` has two tiers for non-Python
languages, tree-sitter (`hivelane[symbols]`) and a regex/brace heuristic, and
both give one format:

* qualified by containment with `.`: `Room.check_edit`, `Outer.Inner.run`;
* Go methods by receiver type, pointer or not, named or not: `Server.Handle`,
  `Stack.Push` for `func (s *Stack[T]) Push`;
* generic arguments and paths dropped: `impl<T> Foo<T>` and
  `impl From<T> for a::Foo<T>` are both `Foo`; `type Stack[T any]` is `Stack`;
* JS/TS methods only directly inside a class or interface (a semicolon-free
  bare call `doThing(x)` is not a definition), interface members included;
* Ruby one-line (`def a; 1; end`) and endless (`def b = 2`) defs end on their
  own line;
* Python top-level and class-level assignments to a single name are their own
  definitions (`LIMIT`, `Store.timeout`), so two agents changing different
  constants do not both count as `<module>`. Tuple unpacking, chained and
  attribute targets stay `<module>`, and inside a function the function is
  the unit.

`hivelane/tests/symbol_cases.py` holds the shared fixtures; the heuristic is
checked against them in every test run and tree-sitter when it is installed.
Lines are counted on `\n` only everywhere (pre_edit prediction, post_edit
ranges, both tiers), and a UTF-8 BOM no longer pushes Python off `ast`.

## Several agents per person

Every agent is its own party to these checks. The daemon gives each agent
session a lane, which is a relay member of its own named after you: the first
chat is `ada`, a second chat is `ada-claude`, Cursor beside Claude Code is
`ada-cursor`, and a Claude Code subagent is `ada-explore-3f2a` (its type and a
short id). Their collisions are checked like anyone else's, with one
exception. Agents of the same chat never block each other. A subagent editing
a file its parent just touched is treated as a hand-off and allowed. Two
subagents of one chat in the same file get a warning. The daemon names the
chat's other lanes on each edit check, so the relay decides this itself and
the dashboard shows the same decision the agent got. A subagent's lane shows
the task it was given as its intent and closes a few seconds after it
finishes. Idle lanes close after 15 minutes.

A [room task](tasks.md) adds one more rule. While a task is claimed, its
files are reserved. A teammate's edit to one of them is blocked with
`scope: "task"` ("server/api.py is reserved by adrian's task T1"), unless a
live edit by someone else already decides the check. A task can also reserve
whole directories ([areas](tasks.md#areas)). The most specific reservation of
the file decides alone: the file itself, then the nearest reserved directory.
An always-warn file that is only inside an area gives a `warn` with scope
`task`; a live edit by someone else, if there is one, is reported instead.
The claimer's own lanes
are exempt: the daemon names them on every edit check (`own_names`).

If the relay will not admit a lane (a room that requires approval, a full
room), that agent falls back to sharing your main lane and the daemon tries
again two minutes later. `HIVELANE_LANES=0` turns lanes off.

## Dashboard

* Each lane shows **Unpushed: N files** when its member has pending work;
  the lane's detail lists the files (symbols, and how long each has been
  pending), oldest first.
* Each lane shows a **branch badge**, the agent's **active plan** (summary;
  planned files as hollow markers, filled once the agent has edited them), and
  the **symbols** touched per changed file.
* Each warn/block chip shows its scope label and **Useful / Noise** buttons.
  A vote sends `{type:"decision_feedback", decision_id, useful}` over the
  dashboard's spectator socket, once per decision (buttons disable after).
  Live tallies come back as `decision_feedback_update`.
* Analytics → **Detection quality** aggregates useful vs noise votes per scope
  for decisions seen this session.

## Feedback loop

Votes are cheap labels from the people being interrupted. Per-scope noise
share tells us which rules to relax (e.g. if "different function" warns are
mostly noise, drop them to allow).

Votes are rare, so each daemon also labels the warn/block decisions its user
received from what happened next: a git merge or rebase conflict on the file,
upstream changes landing in the same (or other) definitions, plus votes from
the dashboard or `hivelane feedback`. Those labels feed a per-repo
**calibration** that can down-rank warn classes that keep turning out
harmless (advisory by default, never blocks), the `hivelane stats` ledger and
the dashboard's "Collisions prevented (from outcomes)" card, and
`hivelane stats --export DIR` writes them, anonymized, as new sessions for
the benchmark below (`--sessions DIR`). All of it: [outcomes](outcomes.md).

## Semantic matching (`server/semantic.py`)

Pure, stdlib-only, no server imports.

* `similar_intents(text, others, threshold=0.8)`, returns `(user_id, score)`
  for peer intents describing the same task. Text is normalized (camelCase /
  snake_case split, lowercase), stopwords and generic coding verbs dropped,
  lightly stemmed; the score blends char-trigram cosine (0.5) with token
  Jaccard (0.5), mapped onto a 0..1 confidence scale where 0.8 corresponds to
  the calibrated lexical cutoff (0.32 raw).
* `HIVELANE_EMBEDDINGS=fastembed` switches to sentence embeddings if the
  optional `fastembed` package is installed (lazy import; any failure falls
  back to lexical). It is not a dependency.
* `files_mentioned(text, known_paths)`, fuzzy path/basename/stem/symbol
  matching: "fix the room broadcast" → `server/room.py`.

Calibration on `server/tests/fixtures/intent_pairs.json` (40 labelled pairs):
precision 1.00, recall 1.00 at the default threshold, and anywhere in
0.6–0.9. The fixture separates cleanly, so treat these numbers as an upper
bound until real prompts are collected.

## Benchmark (`scripts/benchmark_decisions.py`)

Replays `benchmarks/sessions/*.json` (31 sessions, 41 labelled `check_edit`
calls) against `server.room.Room` in-process, twice: a file-level baseline
(symbols, ranges, branch, plans stripped) and the full engine.

```
rule=block (interrupts the agent)
  engine      prec recall    FPR   FP   TP
  baseline    0.57   0.59   0.53   10   13
  full        1.00   0.50   0.00    0   11
rule=alert (any warn or block)
  baseline    0.56   0.86   0.79   15   19
  full        0.59   1.00   0.79   15   22
```

* False-positive **blocks** fall 10 → 0 (-100%, target was -50%): different
  functions and other branches are downgraded to warn.
* False-positive **alerts** are unchanged (15 → 15) by design: those cases
  still warn, now with a scope that says why. Recall rises because plans now
  warn.
* Block recall drops (13 → 11 TP): the two `nearby_lines_*` sessions (different
  symbols, ranges 3 lines apart) warn instead of block because symbols are
  judged before line proximity.

Run with `-v` for per-check rows, and `--sessions DIR` to add sessions
exported from real use (`hivelane stats --export DIR`, [outcomes](outcomes.md#export)).
