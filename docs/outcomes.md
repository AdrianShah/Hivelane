# Outcomes and calibration

Hivelane warns when it thinks two agents are about to collide. Most warnings
in the [benchmark](conflict-detection.md#benchmark) are false alarms (0.79
false-positive rate at warn level, on only 41 hand-labelled checks), and the
dashboard's Useful / Noise votes are rare. So each daemon also **records every
warn and block its user's agents receive, labels it later from what really
happened**, and uses those labels for three things:

1. a per-repo **calibration** that can down-rank warn classes that keep
   turning out harmless (advisory by default);
2. a **ledger**: warnings issued, collisions likely prevented, false alarms,
   in `hivelane stats` and the dashboard;
3. an opt-in **export** of the labelled decisions, anonymized, as
   `benchmarks/sessions/*.json` files, so the benchmark can grow from real use.

Everything is local to your machine. Only the ledger's counts (no paths,
symbols, branches or names) are sent to your room, and never in an e2e room.

## What is recorded

For each `warn` or `block` an edit check returned, the daemon keeps (in
`~/.hivelane/outcomes/<hash of the repo root>.json`, owner-only, at most 4000
per repo): the file, the scope, the decision, your agent's symbols and line
ranges, your branch, the peers it named (name, their symbols, branch, how long
ago) and the relay's `decision_id`. It also notes whether the same agent
session edited the file within 2 minutes ("went ahead") or not ("held off").

Recording happens on the daemon after the relay answers; the hook path gains
an in-memory append. Writes, git probes and the ledger run in a background
task. Any failure in this code is logged once and ignored: edits always go
ahead. `HIVELANE_OUTCOMES=0` turns it all off.

## Labels

Evidence is gathered for 7 days after a decision (the **horizon**):

| Evidence | How it is captured | Label |
|----------|--------------------|-------|
| A vote: `hivelane feedback ID useful\|noise` on this machine | recorded directly by the CLI or daemon | useful: `conflict`; noise: `no_conflict` |
| A **merge conflict** on the file during a merge, rebase, cherry-pick or revert | every 30 s, and from the git hooks below: while `MERGE_HEAD`, `CHERRY_PICK_HEAD`, `REVERT_HEAD`, `REBASE_HEAD`, `rebase-merge/` or `rebase-apply/` exists, the paths `git diff --name-only --diff-filter=U` lists plus the `# Conflicts:` list git writes into `MERGE_MSG` (which survives staging the resolution) | `conflict` |
| **Upstream changes landed** in the file (a merge, pull or rebase brought them in without a conflict on it) | new entries in the HEAD reflog (a file read from a saved offset); the files the other side changed (`git diff --name-only <merge-base> <new>`) and, for files with a record, the definitions those hunks touch | same definitions your agent was editing: `conflict`; other definitions: `no_conflict`; no symbols on either side: `no_conflict` only if your agent went ahead (both sides changed the file and it merged cleanly), else no label |
| Nothing within the horizon | | `unknown` (counted on neither side) |

Precedence: a vote, then a merge conflict, then landed changes.

The dashboard's Useful / Noise buttons still send a vote to the room, but the
tally the relay broadcasts (`decision_feedback_update`) is not used as a
label: any room participant can vote on any decision, so a peer could
otherwise relabel your real conflicts as false alarms and quiet your
warnings. Only votes made on your own machine count. Until the
horizon passes with no evidence a decision is `pending`.

Honest limits: a merge conflict "on the file" may come from someone else's
change than the warned-about peer; landed changes are matched by file and
definition, not by author (git authors and room names are not linked). Labels
are evidence, not proof. That is why calibration needs many of them and the
ledger says "likely".

### Git hooks (optional)

The daemon probes every repo that has open records every 30 seconds, which
needs no setup. `hivelane githook install --outcomes` adds `post-merge` and
`post-rewrite` hooks that ask it to probe immediately, chained to any hook you
already have (the old one is kept as `<hook>.hivelane-prev` and still runs),
and the existing `pre-commit` check also triggers a probe when it runs during
a merge resolution commit. The hooks never fail; `hivelane githook uninstall`
restores what was there.

## Calibration

A **warn class** is the decision's scope plus a path pattern: the top
directory and extension (`symbol|frontend/**/*.tsx`), falling back to the
scope alone (`symbol`) when the pattern has too few labels. For each class,
labelled outcomes are weighted with a 30-day half-life.

A warning is quieted only when **all** of these hold:

* it is a `warn`, never a `block`;
* its scope is not `task` (a reservation someone made on purpose);
* it does not share a definition with the peer's (a "same function" warn
  that is only a warn because it is older than the block window stays);
* its class has at least 20 decayed labelled outcomes
  (`calibration_min_samples`, never below 10);
* the 95% Wilson upper bound of the class's conflict rate is at most 10%;
* no warning in the class led to a conflict in the last 14 days (one
  conflict re-arms the class at once, whatever the rate).

Calibration keeps recording and labelling quieted warnings, so if they start
causing conflicts the class re-arms by itself.

`.hivelane.toml` (or your personal `~/.hivelane/config.toml`):

```toml
calibration = "advisory"       # "off", "advisory" (default) or "on"
calibration_min_samples = 20   # at least 10
share_ledger = true            # false: the room's dashboard gets no ledger
```

* `advisory` (the default) changes no decision. A warning calibration would
  quiet keeps its decision and gains an explanation, e.g. *calibrated: 23 of
  24 different-function warnings on frontend/\*\*/\*.tsx in this repo turned
  out harmless (conflict rate at most 9%, 95% bound), none led to a conflict
  in 14 days*. That is useful to the agent (it can go ahead with more
  confidence) and lets you see what `on` would do before trusting it.
* `on` turns those warnings into `allow` for your agents. The relay still made
  its decision, so the dashboard still shows it; `hivelane stats` counts it as
  quieted and `--recent` tags it.
* `off`: record and label, never calibrate.

Why advisory first: labels start sparse and noisy, silently dropping
warnings is the kind of surprise that loses trust, and the value of the
feature (fewer interruptions) can be confirmed with `hivelane stats
--calibration` before anything is suppressed.

`hivelane stats --calibration` prints each class with its counts, the
conflict-rate bound and why it is (or is not) quiet.

## The ledger

`hivelane stats` (this repo; `--all` for every repo) and the dashboard's
Analytics → **Collisions prevented (from outcomes)** card show:

| Number | Definition |
|--------|------------|
| Warnings, blocks | warn/block decisions your agents received |
| Likely prevented | labelled `conflict`, and the agent held off: a block, or no edit to the file by the same session within 2 minutes |
| Conflicts anyway | labelled `conflict`, but the agent edited the file within 2 minutes |
| False alarms | labelled `no_conflict` (how many by a vote is shown separately) |
| Unlabelled | `pending` or `unknown`: counted on neither side |
| Quieted | warnings calibration turned into allow (`calibration = "on"`) |

"Likely prevented" is not a counterfactual: Hivelane cannot know the
collision would have happened. It means the warning pointed at something that
turned out to be real and the agent did not barge in. The dashboard's
session-only "Prevented" figure is a different, cheaper heuristic (an agent
moved to another file after a decision).

The dashboard card sums the members' ledgers. Each daemon sends its counts as
an [`outcome_ledger`](protocol.md#outcome_ledger) when they change (at most
once a minute per repo), unless `share_ledger = false` or the room is e2e. In
an e2e room the card says to run `hivelane stats` locally.

## Export

```bash
hivelane stats --export /tmp/my-sessions
python scripts/benchmark_decisions.py --sessions /tmp/my-sessions
```

Writes each labelled decision whose situation the benchmark harness can
replay (scopes `symbol`, `file`, `branch` and `plan`; `lines` is skipped
because peers' line ranges are not recorded, and `intent`, `pending` and
`task` have no harness event) as one session file. Anonymized:

* paths: every directory and file name replaced by a keyed hash, extensions
  kept, plus the generic names the engine's rules look at (`package.json`,
  `pyproject.toml`, `*.lock`, `.github`...);
* symbols and branches: keyed hashes (`<imports>` and `<module>` kept);
* people: `me`, `peer1`, `peer2`; times relative to the first event;
* the key is random per export, so hashes cannot be reversed with a
  dictionary of likely names and two exports do not link up.

Line numbers and timings are kept, since the engine needs them. Nothing is
uploaded; read the files before you share them (for example in a pull request
that adds them to `benchmarks/sessions/`). Each pre_edit also carries
`recorded_decision`, `recorded_scope` and `label_source`, which the harness
ignores.

## e2e rooms

Recording, labels and calibration work the same (they are local). The ledger
is not sent. Votes from `hivelane feedback` still go to the room as
`decision_feedback` (a random id and a boolean). The export only ever writes
local files, hashed as above.
