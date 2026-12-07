# Ghost merge

Edit checks catch two agents in the same code at the same moment. They miss
the merge itself. Ada's unpushed edit and raj's uncommitted one may touch
neighbouring lines. Or ada changes `connect()`'s parameters while raj's agent
writes a new caller in another file. Both show up only at the next pull, or
in CI. A **ghost merge** rehearses that merge in the daemon while both people
are still mid-task, and warns before anyone opens a pull request.

It is **off by default** and runs only in the daemon, never on the hook
path. Your working tree, index, refs and object store are never written.

## Turning it on

In the repo's `.hivelane.toml`:

```toml
[ghost_merge]
enabled = true
# Optional, and only after `hivelane ghost-merge trust` (see below).
check = "mypy src"            # or ["npx", "tsc", "--noEmit"]; no shell
timeout_seconds = 60          # check timeout, 1-600; the process group is killed after it
max_files = 50                # teammates' files rebuilt per round, 1-500
max_tree_files = 5000         # no check on a working tree with more files than this
max_tree_mb = 256             # ... or more bytes than this
interval_seconds = 60         # at least this long between rounds per repo (10 or more)
link = ["node_modules"]       # untracked paths symlinked into the scratch copy
check_in_cleartext_rooms = false
```

Set `HIVELANE_GHOST_MERGE=0` in the daemon's environment to turn it off
everywhere. An invalid table turns the feature off for that repo, and
`hivelane status` says why.

## What the daemon knows about a teammate's work

| Source | Used | Notes |
|--------|------|-------|
| Activity diffs | yes | One unified diff per agent edit (old to new content, 2 lines of context, at most 60 KB, secrets redacted). Clear text in a plain room. In an e2e room the diffs travel inside the encrypted blob, and the daemon opens them with the room key. |
| `branch`, `base_commit` | yes | Sent with each activity. In e2e rooms the real values come from the blob, and the relay sees only keyed hashes. |
| Pending reports | no | These name unpushed files and symbols but carry no content, so nothing can be rebuilt from them. They already produce `pending` warnings ([conflict detection](conflict-detection.md#unpushed-work)). |
| Remote-tracking branches | yes | A teammate's pushed branch counts only once something else has fetched it (you, or your IDE's autofetch). The daemon never runs `git fetch`, because that needs the network and your credentials. |

The daemon never sees edits made outside an agent hook (a person typing in
their editor), diffs the sender withheld (`share_diffs = false`, a sensitive
file), or diffs cut to fit a message. For those files nothing can be rebuilt.

## A round

A round runs at most every `interval_seconds` and only when something
changed: a new teammate diff, a local edit, or anything `git status` or HEAD
shows. Rounds run one at a time, in a worker thread. For each teammate (their
agent lanes count as one person), most recent first:

1. **Rebuild.** For each file their diffs name (at most `max_files` per
   round), the daemon looks for a base those diffs apply to, in order. It
   tries their `base_commit` if this repo has it, then your merge-base with
   the default remote branch, then your HEAD. If none fits, it tries
   applying their diffs on top of your file. If even that fails, they
   changed the file in ways the daemon never saw, and the file is listed as
   **unverified** in `hivelane status`, with no warning.
2. **Textual merge.** `git merge-file` merges your file, the base and theirs,
   on temporary files. Conflicting hunks are a finding.
3. **Pushed branch.** If their branch exists as a remote-tracking ref and is
   not already in your HEAD, `git merge-tree --write-tree` merges it with
   HEAD. Objects go to a scratch object directory, not your repo's. This
   compares commits only: your uncommitted work is not part of it.
4. **Check** (opt-in). Your working tree (tracked files plus untracked,
   non-ignored ones) is copied to a temporary directory. Their rebuilt files
   are laid over the copy, and the check runs there with your environment,
   minus variables named like `*KEY*`, `*TOKEN*`, `*SECRET*` or
   `*PASSWORD*`. To keep a teammate's half-finished work from being blamed on
   the merge, a merged failure counts only when:
   * their changes alone (laid over the merge-base) pass the check, or fail
     only the way your tree does, and
   * the merged output has lines naming a project file that appear with
     neither side alone, or your tree alone passes.

   When the merged run fails, the check runs again for your tree alone
   (cached until your tree changes) and for their changes alone. A round
   runs at most `1 + 2 × 3` checks (three teammates at most), each killed at
   `timeout_seconds`, and on POSIX they run at lower priority (nice 10). The
   scratch copy is deleted after the round. Copies a crashed daemon left
   behind are swept on the next start.

## Where results show up

* **Edit checks.** The next `pre_edit` on an affected file gets a warn-level
  note, never a block, and the same finding repeats at most every 10
  minutes per file. Examples:
  `ghost merge: your app/db.py and ada's in-flight edits to it conflict (2 conflicting hunks); coordinate before you go further`,
  `ghost merge: with ada's in-flight changes merged in, the check fails (caller.py:2: error: Missing positional argument "port"), though it passes for each side alone`.
  For check findings, the affected files are the project files the new
  output lines name. If no line names one, they are the files changed on
  either side.
* **`hivelane status`.** A ghost-merge line per repo shows when it last ran,
  the check's state (passed, timed out, skipped and why, not trusted), each
  finding, and how many files could not be rebuilt. `GET /status` carries the
  same data as `ghost_merge`.
* **Desktop bee.** A new finding turns it amber, like a live overlap.

The web dashboard does not show ghost-merge findings. Showing them there
would mean sending a new message through the relay, and in a plain room that
would reveal the conflicting files and output to the relay.

## Security

* **A committed command never runs on its own.** `check` comes from the
  committed `.hivelane.toml`, which anyone who can push to the repo can
  change. The daemon runs it only after you approve that exact command for
  that repo with `hivelane ghost-merge trust` (`--revoke` to undo). The
  approval is a hash of the repo path and the argument list, kept in
  `~/.hivelane/ghost_merge_trust.json` (0600). A changed command needs
  approving again.
* **A check runs teammates' unreviewed code.** Their rebuilt files sit in
  the scratch copy. A test runner will execute them (a `conftest.py`, a
  module imported at test time), and so can a type checker or linter whose
  configuration they changed. Prefer checks that only read code (`mypy`,
  `tsc --noEmit`, `ruff`), and enable them only in rooms whose members you
  trust with your machine.
* **Plain-text rooms.** There the relay operator could forge a teammate's
  diffs, so the check is skipped unless `check_in_cleartext_rooms = true`.
  Textual merges still run, because they only ever produce a warning. In e2e
  rooms the diffs are authenticated with the room key: only diffs from a
  blob that opens under it are used, and cleartext diffs on a teammate's
  activity (no blob, or one that does not open) are dropped.
* **Paths.** Paths from the relay must be repo-relative with no `..`. Every
  write is confined to the scratch directory. Branch names are checked
  before they are used as refs.
* **Wire.** The only protocol change is an optional `base_commit` on
  `activity_update` (see [protocol](protocol.md#activity_update)). The relay
  already received it with each `activity`, as a keyed hash in e2e rooms.
  Nothing else new leaves the machine.

## Limits

* Rebuilding needs every diff a teammate made to the file since a base this
  repo knows. Edits outside agent hooks, withheld or truncated diffs, files
  over 2 MB, binary or non-UTF-8 files, and files without a trailing newline
  edited on their last line all give up (unverified), never guess.
* Rebuilding is bounded: a replay of one file's diffs gives up (unverified)
  after 1,000,000 line comparisons finding where hunks fit, or when the
  rebuilt file passes 2 MiB, and a round stops rebuilding after 10 seconds,
  listing the files it did not reach as unverified.
* Diffs are kept for 8 hours after a file's last edit, at most 200 per file,
  2,000 files and 16 MiB in all. The oldest are dropped first, and those
  files then rebuild only on top of your version.
* Lanes are grouped by name: `ada-codex` counts as `ada` when `ada` is in
  the room. A teammate really named `ada-codex` would be merged with `ada`.
* Secrets the sender's redaction replaced stay replaced in the rebuilt file.
* The pushed-branch merge sees only what was fetched, and only your HEAD.
* A check's environment must work from a copy of the tree. Dependencies
  outside it (a virtualenv, `node_modules`) need `link` or an absolute
  interpreter in `check`.
* The process-group kill is POSIX. On Windows only the check process itself
  is killed at the timeout.
