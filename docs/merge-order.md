# Merge order

When several people have unpushed work that touches the same code, someone
lands first and everyone else rebases. The order does not decide *whether*
overlapping hunks conflict, but it decides who resolves them and how much of
their own work sits on the conflicting side. Hivelane suggests an order from
what the room already knows about everyone's [unpushed
work](conflict-detection.md#unpushed-work):

```text
$ hivelane order
Land alice's branch first; bob then rebases over server/room.py (Room.check_edit). The other order leaves alice more to resolve (1.82 vs 0.179). carol overlaps nobody: any time.
    1. alice        feat/alice #212  Land first: bob then rebases onto it.
    2. bob (you)    feat/bob #215    Then rebase onto alice in server/room.py (Room.check_edit), and land.
    - carol         docs             Overlaps nobody's unpushed work: lands cleanly at any time.
  overlaps:
    alice & bob: server/room.py (Room.check_edit: same definitions)
```

It is advice. Nothing is blocked or reordered; land in whatever order you like.

## Where to see it

* **`hivelane order`** in a coordinated repo prints the order for that repo
  (`--all` for every repo of the room, `--json` for scripts). See the [CLI
  reference](cli.md#hivelane-order).
* **The dashboard** shows a *Merge order* card on the Dashboard view whenever
  at least two people's unpushed work overlaps. It refreshes a few seconds
  after any pending report changes, and has a Refresh button.
* **The relay** answers a [`merge_order_request`](protocol.md#merge_order_request)
  from any socket admitted to the room (member daemons and dashboards), to the
  requester only, so other clients can build on it.

## What it compares

Each daemon reports, per repo, the files its user changed but has not pushed,
the definitions the unpushed hunks touch, and now also the **base lines** they
replace: the line ranges of the merge-base version (old side of `git diff -U0
<merge-base>`), with the merge-base commit (`base_rev`). Base line numbers mean
the same thing in two teammates' reports when both diff against the same
commit, so they are compared only then.

For every two people and every file both change, the finest evidence both
sides have decides:

| scope | when | weight |
|-------|------|--------|
| `symbol` | both name definitions and share some | 1 per shared definition (+¼ if both also change imports) |
| `imports` | both only share the import block | ¼ |
| `lines` | base lines overlap or touch (same base commit); also for disjoint definitions whose lines literally overlap | ½ + 1 per 20 overlapping lines, at most 3 |
| `file` | nothing finer to compare (no symbols or lines, different base commits, or a manifest/lockfile/config file) | 1 |
| `disjoint` | different definitions, or distant lines | 0: git merges these cleanly |

**Who rebases.** If A lands first, B resolves the overlap, in proportion to
how much of the overlap is B's: per file, `weight × 2 × size_B / (size_A +
size_B)`, where size is the changed base lines when both sides have them, else
the number of definitions each side touches, else equal. The two orders of a
pair always add up to twice its weight, and the bigger change lands first: the
smaller one is cheaper to rebase.

**Many people.** People whose work overlaps form groups (an edge where the
pair's weight is above zero). Each group is ordered to minimise the summed
rebase cost over every pair (who lands before whom): exhaustively for groups
of up to 10 people, greedily with a neighbour-swap pass beyond that (the
answer then says so). Ties go to the oldest unpushed work, then the name.
People who overlap nobody are listed last as "any time". Each step says whom
it rebases onto and over which files; the summary gives the cost of the chosen
order against the worst one for groups of three or more. At most 64 reports
per repo are compared (oldest first), and one answer compares at most 20,000
shared files across all its repos: people are added oldest first while their
comparisons fit, and the rest are listed as not ordered.

The computation is pure and deterministic (`server/merge_order.py`): the same
reports always give the same answer, in any input order. The relay computes
it in a worker thread, one answer at a time, never on the event loop that
serves the rooms; a request to a room that already has an answer in progress
gets `reason: "rate_limited"`.

## Pull requests (optional)

When the [GitHub CLI](https://cli.github.com/) is installed and signed in,
`hivelane order` matches each person's branch to an open pull request of the
repo (`gh pr list`) and shows its number (`--json` adds a `pr` object to the
step). It is a nicety: without `gh`, outside GitHub, offline or with
`--no-prs`, the order is the same and names branches only. The lookup runs on
your machine with your `gh` login, with a 5 s timeout, and never fails the
command.

## End-to-end encrypted rooms

In an [e2e room](security.md#end-to-end-encryption) the relay sees paths,
symbols, branches and the merge-base commit only as `h:` keyed hashes. Overlap
needs only equality, so the relay computes **the same order**; its reason
sentences then name hashes. Every step of the answer carries that member's
`pending` blob, so:

* the daemon behind `hivelane order` opens the blobs with the room key, learns
  the names and prints them (a blob it cannot open leaves that hash as is);
* a dashboard with the key shows names (it already opened the same blobs on
  `pending_update`); one without shows `🔒 3f9a1c` placeholders.

Base line numbers are sent as numbers, as edit line ranges already are (see
what the relay [still sees](security.md#end-to-end-encryption)). Manifests,
lockfiles and other always-warn files are sent with no symbols and no lines in
an e2e room, so they are compared as whole files, as the relay would in a
cleartext room.

## Settings

| where | setting | default | effect |
|-------|---------|---------|--------|
| relay | `HIVELANE_MERGE_ORDER` | `1` | `0` answers every request with `reason: "disabled"` |
| relay | `HIVELANE_MERGE_ORDER_INTERVAL_SECONDS` | `2` | per-socket minimum interval, counted from the previous answer; faster requests get `reason: "rate_limited"` |
| daemon | `HIVELANE_PENDING` | `1` | `0` stops pending reports, and with them this machine's place in the order |

## Limits

* It knows only what daemons report: work on a machine without a running
  daemon, or ignored by `.hivelane.toml`, is invisible.
* A truncated report (over 200 files) is flagged; its overlaps may be
  undercounted.
* Line ranges are compared only on the same merge-base. Teammates on
  different merge-bases are compared by definitions, or by whole files.
* Semantic dependencies (bob's change calls a function alice adds) are not
  modelled: textual overlap only.
