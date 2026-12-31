"""Merge order advice: in which order should the room's unpushed work land?

The relay holds each member's pending report per repo (pending_changes:
files, the definitions their unpushed hunks touch, and the base lines they
replace). Two reports that change the same code conflict when the second one
is rebased onto the first, whichever lands first; but the order still decides
*who* resolves the conflict and how much of their own work sits on the
conflicting side. This module turns those reports into a suggested landing
order and says why.

Pure and deterministic: no I/O, no clock, no randomness, no dict-order
dependence. Same reports in, same plan out, which is what the tests pin.

How it works, per repo:

1. **Pairwise overlap.** For every two members and every file both change,
   the finest evidence both reports carry decides the file's scope:

   * both name definitions: shared ones are a `symbol` overlap (weight 1 per
     shared definition; an import block alone is `imports`, weight 1/4); none
     shared is `disjoint` (git merges different hunks cleanly), unless the
     base lines literally overlap, which is a `lines` overlap;
   * else both carry base line ranges of the same base commit: overlapping
     or adjacent ranges are a `lines` overlap weighted by how many lines
     overlap; distant ones are `disjoint`;
   * else `file`: nothing finer to compare, weight 1 (assume one region).

   Manifests, lockfiles and other always-warn files are judged `file`
   whatever they name, as the edit checks do.

2. **Asymmetric cost.** Landing a first leaves b to resolve each overlap, in
   proportion to how much of the overlap is b's: per file,
   `weight * 2 * extent_b / (extent_a + extent_b)`, where extent is the
   changed base lines when both sides have them, else the definitions each
   side touches, else equal. So the two orders of a pair always add up to
   twice the pair's weight, and the bigger change lands first.

3. **Order.** Members form an overlap graph (an edge where the pair's weight
   is above zero); each connected group is ordered on its own to minimise
   the summed rebase cost over every ordered pair (the linear ordering
   problem), exhaustively for groups of up to EXACT_LIMIT members, else
   greedily with an adjacent-swap pass. Ties go to the oldest pending work,
   then the user id. Members that overlap nobody land any time and are
   listed last.

e2e rooms: paths, symbols, branches and base commits are h: hashes. Overlap
needs only equality, so the plan is the same; the reason text then names
hashes, which a daemon or dashboard holding the key turns back into names
(each step carries its member's pending blob for that).

Weights are integers (milli-units) internally so ties are exact; the wire
carries them as floats rounded to 3 decimals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Iterable, Optional

try:
    from .models import MergeOverlap, MergePair, MergePlan, MergeStep, PendingUpdate
    from .room import IMPORTS_SYMBOL, is_always_warn_file
except ImportError:  # Render rootDir=server
    if __package__:  # imported as server.*: a real missing dependency, not the flat tree
        raise
    from models import MergeOverlap, MergePair, MergePlan, MergeStep, PendingUpdate  # type: ignore[no-redef]
    from room import IMPORTS_SYMBOL, is_always_warn_file  # type: ignore[no-redef]

# Milli-units: 1000 = one conflicting definition (or one file of unknown shape).
UNIT = 1000
SYMBOL_WEIGHT = UNIT
IMPORTS_WEIGHT = UNIT // 4
FILE_WEIGHT = UNIT
# A lines overlap: half a unit plus a unit per 20 overlapping lines, at most 3.
LINES_BASE_WEIGHT = UNIT // 2
LINES_PER_UNIT = 20
LINES_MAX_WEIGHT = 3 * UNIT
# Hunks this close (in base lines) conflict in git even without sharing a
# line: 1 = adjacent hunks count, as git's merge treats them.
LINE_PROXIMITY = 1
# Groups up to this size are ordered exhaustively (2^n * n^2 steps).
EXACT_LIMIT = 10
# Members per repo considered (the oldest pending work first); a bigger room
# gets an order for these and the rest listed as not ordered.
MAX_MEMBERS = 64
# Overlapping files listed per pair, and named in a reason sentence.
MAX_PAIR_FILES = 20
NAMED_FILES = 3
NAMED_SYMBOLS = 3
# An extent above this many lines counts as this many (one runaway file must
# not decide a whole order).
MAX_EXTENT = 5000
# Shared files compared per answer, across every repo it plans: what bounds
# the work of one merge_order_request (pairs x shared files), since reports
# outlive their sockets and each may name 200 files. Members are taken oldest
# first while their comparisons fit; the rest are listed as not ordered.
MAX_FILE_COMPARISONS = 20_000


@dataclass(frozen=True)
class _File:
    path: str
    symbols: frozenset[str]
    ranges: tuple[tuple[int, int], ...]
    whole: bool  # always-warn: judged as a whole file


@dataclass
class _Member:
    user_id: str
    update: PendingUpdate
    since: float
    files: dict[str, _File]


@dataclass
class _Overlap:
    path: str
    scope: str
    symbols: tuple[str, ...] = ()
    lines: int = 0
    weight: int = 0
    # Each side's share of the file, for the asymmetric cost.
    extent_a: int = 1
    extent_b: int = 1


@dataclass
class _Pair:
    a: str
    b: str
    files: list[_Overlap] = field(default_factory=list)
    weight: int = 0
    # Rebase work left to b when a lands first, and to a when b does.
    cost_a_first: int = 0
    cost_b_first: int = 0


def _merged(ranges: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for start, end in sorted((max(1, min(a, b)), max(1, max(a, b))) for a, b in ranges):
        if out and start <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return tuple(out)


def _span(ranges: tuple[tuple[int, int], ...]) -> int:
    return sum(end - start + 1 for start, end in ranges)


def lines_overlap(
    a: tuple[tuple[int, int], ...], b: tuple[tuple[int, int], ...], proximity: int = LINE_PROXIMITY
) -> Optional[int]:
    """Base lines a and b share (merged ranges), at least 1 when they are
    only within proximity of each other; None when they are further apart.

    Both are sorted and disjoint (_merged), so one linear walk sees every
    pair of ranges that can touch: O(len(a) + len(b)), not their product."""
    shared = 0
    near = False
    i = j = 0
    while i < len(a) and j < len(b):
        a_start, a_end = a[i]
        b_start, b_end = b[j]
        low, high = max(a_start, b_start), min(a_end, b_end)
        if low <= high:
            shared += high - low + 1
        elif low - high <= proximity:
            near = True
        # The range that ends first cannot reach anything after the other.
        if a_end < b_end:
            i += 1
        else:
            j += 1
    if shared:
        return shared
    return 1 if near else None


def _lines_weight(overlap: int) -> int:
    return min(LINES_MAX_WEIGHT, LINES_BASE_WEIGHT + overlap * UNIT // LINES_PER_UNIT)


def _member(update: PendingUpdate) -> _Member:
    files: dict[str, _File] = {}
    for pending in update.files:
        if not pending.path or pending.path in files:
            continue
        files[pending.path] = _File(
            path=pending.path,
            symbols=frozenset(s for s in pending.symbols if s),
            ranges=_merged(pending.line_ranges),
            whole=is_always_warn_file(pending.path),
        )
    known = [f.since for f in update.files if f.since > 0]
    return _Member(
        user_id=update.user_id,
        update=update,
        since=min(known) if known else update.timestamp,
        files=files,
    )


def compare_file(fa: _File, fb: _File, same_base: bool) -> _Overlap:
    """How two members' changes to one file overlap (see the module doc)."""
    path = fa.path
    comparable = same_base and bool(fa.ranges) and bool(fb.ranges)
    if comparable:
        extent_a, extent_b = (min(MAX_EXTENT, _span(fa.ranges)), min(MAX_EXTENT, _span(fb.ranges)))
    elif fa.symbols and fb.symbols:
        extent_a, extent_b = len(fa.symbols), len(fb.symbols)
    else:
        extent_a = extent_b = 1
    overlap = _Overlap(path=path, scope="file", weight=FILE_WEIGHT, extent_a=extent_a, extent_b=extent_b)
    if fa.whole or fb.whole:
        return overlap
    if fa.symbols and fb.symbols:
        shared = fa.symbols & fb.symbols
        named = sorted(s for s in shared if s != IMPORTS_SYMBOL)
        if named:
            overlap.scope, overlap.symbols = "symbol", tuple(named)
            overlap.weight = SYMBOL_WEIGHT * len(named) + (IMPORTS_WEIGHT if IMPORTS_SYMBOL in shared else 0)
            return overlap
        # Extraction can mislabel a hunk on a definition boundary: literally
        # overlapping lines collide whatever the names say.
        lines = lines_overlap(fa.ranges, fb.ranges, 0) if comparable else None
        if lines:
            overlap.scope, overlap.lines, overlap.weight = "lines", lines, _lines_weight(lines)
            return overlap
        if shared:  # only the import block
            overlap.scope, overlap.symbols, overlap.weight = "imports", (IMPORTS_SYMBOL,), IMPORTS_WEIGHT
            return overlap
        overlap.scope, overlap.weight = "disjoint", 0
        return overlap
    if comparable:
        lines = lines_overlap(fa.ranges, fb.ranges)
        if lines is None:
            overlap.scope, overlap.weight = "disjoint", 0
        else:
            overlap.scope, overlap.lines, overlap.weight = "lines", lines, _lines_weight(lines)
    return overlap


def _pair(a: _Member, b: _Member) -> Optional[_Pair]:
    shared = sorted(set(a.files) & set(b.files))
    if not shared:
        return None
    base_a, base_b = a.update.base_rev, b.update.base_rev
    same_base = bool(base_a) and base_a == base_b
    pair = _Pair(a=a.user_id, b=b.user_id)
    for path in shared:
        overlap = compare_file(a.files[path], b.files[path], same_base)
        pair.files.append(overlap)
        if overlap.weight:
            total = overlap.extent_a + overlap.extent_b
            pair.weight += overlap.weight
            pair.cost_a_first += 2 * overlap.weight * overlap.extent_b // total
            pair.cost_b_first += 2 * overlap.weight * overlap.extent_a // total
    pair.files.sort(key=lambda o: (-o.weight, o.path))
    return pair


# --- ordering ------------------------------------------------------------------


def _order_cost(order: list[int], cost: list[list[int]]) -> int:
    """Summed rebase work: cost[i][j] is j's work when i lands before j."""
    return sum(cost[order[x]][order[y]] for x in range(len(order)) for y in range(x + 1, len(order)))


def _exact(nodes: list[int], cost: list[list[int]]) -> list[int]:
    """The cheapest order of nodes (already in tie-break order: on equal cost
    the lexicographically smallest sequence of positions wins)."""
    n = len(nodes)
    # best[mask] = (cost, sequence of indices into nodes) of the first |mask| landed.
    best: dict[int, tuple[int, tuple[int, ...]]] = {0: (0, ())}
    for mask in range(1 << n):
        if mask not in best:
            continue
        so_far, seq = best[mask]
        for x in range(n):
            if mask & (1 << x):
                continue
            # x lands after everyone in mask, so rebases onto each of them.
            added = sum(cost[nodes[y]][nodes[x]] for y in range(n) if mask & (1 << y))
            candidate = (so_far + added, seq + (x,))
            nxt = mask | (1 << x)
            if nxt not in best or candidate < best[nxt]:
                best[nxt] = candidate
    return [nodes[x] for x in best[(1 << n) - 1][1]]


def _greedy(nodes: list[int], cost: list[list[int]]) -> list[int]:
    """A good order for a group too big to search: repeatedly land the
    member whose landing now saves the most (what it would make the rest
    redo, minus what they would make it redo), then swap neighbours while
    that lowers the cost."""
    left = list(nodes)
    order: list[int] = []
    while left:
        pick = min(
            left,
            key=lambda i: (sum(cost[i][j] - cost[j][i] for j in left if j != i), left.index(i)),
        )
        order.append(pick)
        left.remove(pick)
    improved = True
    while improved:
        improved = False
        for k in range(len(order) - 1):
            i, j = order[k], order[k + 1]
            if cost[j][i] < cost[i][j]:
                order[k], order[k + 1] = j, i
                improved = True
    return order


def _groups(n: int, edges: dict[tuple[int, int], _Pair]) -> list[list[int]]:
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (i, j), pair in edges.items():
        if pair.weight > 0:
            parent[find(i)] = find(j)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values(), key=lambda g: g[0])


# --- text ----------------------------------------------------------------------


def _describe(overlap: _Overlap) -> str:
    if overlap.scope in ("symbol", "imports") and overlap.symbols:
        shown = ", ".join(overlap.symbols[:NAMED_SYMBOLS])
        more = len(overlap.symbols) - NAMED_SYMBOLS
        return f"{overlap.path} ({shown}{f' +{more}' if more > 0 else ''})"
    if overlap.scope == "lines":
        return f"{overlap.path} ({overlap.lines} overlapping line{'s' if overlap.lines != 1 else ''})"
    return overlap.path


def _files_text(files: list[_Overlap]) -> str:
    hot = [o for o in files if o.weight > 0]
    text = ", ".join(_describe(o) for o in hot[:NAMED_FILES])
    more = len(hot) - NAMED_FILES
    return text + (f" and {more} more file{'s' if more != 1 else ''}" if more > 0 else "")


def _who(member: _Member) -> str:
    return member.user_id if member.update.online else f"{member.user_id} (offline)"


def _score(milli: int) -> float:
    return round(milli / UNIT, 3)


def _pair_summary(pair: _Pair) -> str:
    if pair.weight == 0:
        shared = ", ".join(o.path for o in pair.files[:NAMED_FILES])
        return (
            f"{pair.a} and {pair.b} both change {shared}, in different places: "
            "either order should rebase cleanly"
        )
    where = _files_text(pair.files)
    if pair.cost_a_first == pair.cost_b_first:
        return f"{pair.a} and {pair.b} overlap in {where}: either order leaves the same to resolve"
    first, second = (pair.a, pair.b) if pair.cost_a_first < pair.cost_b_first else (pair.b, pair.a)
    low, high = sorted((pair.cost_a_first, pair.cost_b_first))
    return (
        f"{pair.a} and {pair.b} overlap in {where}: landing {first} first leaves {second} "
        f"less to resolve ({_score(low)} vs {_score(high)})"
    )


# --- entry point ---------------------------------------------------------------


def _within_budget(members: list[_Member], budget: int) -> tuple[int, int]:
    """How many of members (in order) fit in budget shared-file comparisons,
    and the comparisons they take: each one added is compared with every
    earlier one on each file both change. The first always fits (it is
    compared with nobody)."""
    holders: dict[str, int] = {}
    used = 0
    for count, member in enumerate(members):
        adds = sum(holders.get(path, 0) for path in member.files)
        if count and used + adds > budget:
            return count, used
        used += adds
        for path in member.files:
            holders[path] = holders.get(path, 0) + 1
    return len(members), used


def plan_repo(
    updates: list[PendingUpdate], repo_id: str = "", budget: int = MAX_FILE_COMPARISONS
) -> MergePlan:
    """The suggested landing order for one repo's pending reports, comparing
    at most budget shared files."""
    return _plan_repo(updates, repo_id, budget)[0]


def _plan_repo(updates: list[PendingUpdate], repo_id: str, budget: int) -> tuple[MergePlan, int]:
    reports = [u for u in updates if u.files]
    members = sorted((_member(u) for u in reports), key=lambda m: (m.since, m.user_id))
    # One report per member and repo is what the relay keeps; be safe anyway
    # and take the earliest of each member.
    first: dict[str, _Member] = {}
    for member in members:
        first.setdefault(member.user_id, member)
    members = list(first.values())
    extra = members[MAX_MEMBERS:]
    members = members[:MAX_MEMBERS]
    fit, used = _within_budget(members, max(0, budget))
    over_budget = members[fit:]
    members = members[:fit]
    n = len(members)
    plan = MergePlan(repo_id=repo_id)
    if n == 0:
        plan.summary = "No unpushed work is reported in this repo."
        return plan, used

    # Pairwise overlaps, through an index of who changes which file.
    by_path: dict[str, list[int]] = {}
    for index, member in enumerate(members):
        for path in member.files:
            by_path.setdefault(path, []).append(index)
    candidates = sorted({(i, j) for idx in by_path.values() for i, j in combinations(idx, 2)})
    edges: dict[tuple[int, int], _Pair] = {}
    for i, j in candidates:
        pair = _pair(members[i], members[j])
        if pair is not None:
            edges[(i, j)] = pair
    cost = [[0] * n for _ in range(n)]
    for (i, j), pair in edges.items():
        cost[i][j], cost[j][i] = pair.cost_a_first, pair.cost_b_first

    order: list[int] = []
    group_of: dict[int, int] = {}
    loners: list[int] = []
    exact = True
    group_index = 0
    for nodes in _groups(n, edges):
        if len(nodes) == 1:
            loners.append(nodes[0])
            continue
        if len(nodes) <= EXACT_LIMIT:
            ordered = _exact(nodes, cost)
        else:
            exact = False
            ordered = _greedy(nodes, cost)
        for node in ordered:
            group_of[node] = group_index
        order.extend(ordered)
        group_index += 1
    order.extend(loners)

    plan.exact = exact
    plan.cost = _score(_order_cost(order, cost))
    plan.worst_cost = _score(_worst_cost(order, group_of, cost))
    position = {node: k for k, node in enumerate(order)}

    for node in order:
        member = members[node]
        update = member.update
        step = MergeStep(
            user_id=member.user_id,
            agent=update.agent,
            branch=update.branch,
            online=update.online,
            files=len(update.files),
            truncated=update.truncated,
            group=group_of.get(node, -1),
            e2e=update.e2e,
        )
        earlier = [
            other for other in order[: position[node]] if _edge(edges, other, node) is not None
        ]
        step.rebase_onto = [members[o].user_id for o in earlier if _edge(edges, o, node).weight > 0]  # type: ignore[union-attr]
        step.cost = _score(sum(cost[o][node] for o in earlier))
        lead = not any(group_of.get(o) == group_of.get(node) for o in order[: position[node]])
        step.reason = _step_reason(member, node, earlier, order, position, edges, members, lead)
        plan.steps.append(step)

    for _key, pair in sorted(edges.items(), key=lambda item: (-item[1].weight, item[0])):
        plan.pairs.append(
            MergePair(
                a=pair.a,
                b=pair.b,
                score=_score(pair.weight),
                cost_a_first=_score(pair.cost_a_first),
                cost_b_first=_score(pair.cost_b_first),
                files=[
                    MergeOverlap(
                        path=o.path,
                        scope=o.scope,  # type: ignore[arg-type]
                        symbols=list(o.symbols),
                        lines=o.lines,
                        weight=_score(o.weight),
                    )
                    for o in pair.files[:MAX_PAIR_FILES]
                ],
                summary=_pair_summary(pair),
            )
        )
    for member, why in [
        *((m, "the comparison budget for one answer ran out") for m in over_budget),
        *((m, f"only the {MAX_MEMBERS} oldest reports in a repo are compared") for m in extra),
    ]:
        plan.steps.append(
            MergeStep(
                user_id=member.user_id,
                agent=member.update.agent,
                branch=member.update.branch,
                online=member.update.online,
                files=len(member.update.files),
                truncated=member.update.truncated,
                reason=f"Not ordered: {why}.",
                e2e=member.update.e2e,
            )
        )
    plan.summary = _plan_summary(plan, members, order, group_of, edges)
    return plan, used


def _edge(edges: dict[tuple[int, int], _Pair], i: int, j: int) -> Optional[_Pair]:
    return edges.get((min(i, j), max(i, j)))


def _worst_cost(order: list[int], group_of: dict[int, int], cost: list[list[int]]) -> int:
    """The cost of the worst order considered: each group reversed when it was
    searched greedily, else the exact worst (max) order of each small group."""
    total = 0
    groups: dict[int, list[int]] = {}
    for node in order:
        if node in group_of:
            groups.setdefault(group_of[node], []).append(node)
    for nodes in groups.values():
        if len(nodes) <= EXACT_LIMIT:
            negated = [[-c for c in row] for row in cost]
            total += _order_cost(_exact(nodes, negated), cost)
        else:
            total += _order_cost(list(reversed(nodes)), cost)
    return total


def _step_reason(
    member: _Member,
    node: int,
    earlier: list[int],
    order: list[int],
    position: dict[int, int],
    edges: dict[tuple[int, int], _Pair],
    members: list[_Member],
    lead: bool = True,
) -> str:
    later = [o for o in order[position[node] + 1 :] if (_edge(edges, node, o) or _Pair("", "")).weight > 0]
    conflicting = [o for o in earlier if (_edge(edges, o, node) or _Pair("", "")).weight > 0]
    clean = [o for o in earlier if o not in conflicting]
    note = " Its report was cut short, so overlaps may be undercounted." if member.update.truncated else ""
    if not earlier and not later:
        touching = [o for o in order if o != node and _edge(edges, o, node) is not None]
        if touching:
            names = ", ".join(members[o].user_id for o in touching)
            return f"Changes the same files as {names}, in different places: lands cleanly in any order.{note}"
        return f"Overlaps nobody's unpushed work: lands cleanly at any time.{note}"
    if not conflicting:
        names = ", ".join(members[o].user_id for o in later)
        tail = f" {', '.join(members[o].user_id for o in clean)} only share files with it in different places." if clean else ""
        start = "Land first" if lead else "Land next (nothing above conflicts with it)"
        return f"{start}: {names} then rebase{'s' if len(later) == 1 else ''} onto it.{tail}{note}"
    parts = []
    for other in conflicting:
        pair = _edge(edges, other, node)
        assert pair is not None
        parts.append(f"{members[other].user_id} in {_files_text(pair.files)}")
    text = f"Then rebase onto {'; '.join(parts)}, and land."
    if clean:
        text += f" Rebases cleanly onto {', '.join(members[o].user_id for o in clean)}."
    return text + note


def _plan_summary(
    plan: MergePlan,
    members: list[_Member],
    order: list[int],
    group_of: dict[int, int],
    edges: dict[tuple[int, int], _Pair],
) -> str:
    if not group_of:
        if edges:
            return "Unpushed work shares files only in different places: land in any order."
        return "Nobody's unpushed work overlaps: land in any order."
    sentences: list[str] = []
    groups: dict[int, list[int]] = {}
    for node in order:
        if node in group_of:
            groups.setdefault(group_of[node], []).append(node)
    for nodes in groups.values():
        names = [_who(members[x]) for x in nodes]
        if len(nodes) == 2:
            first, second = nodes
            pair = _edge(edges, first, second)
            assert pair is not None
            mine = pair.cost_a_first if pair.a == members[first].user_id else pair.cost_b_first
            theirs = pair.cost_b_first if pair.a == members[first].user_id else pair.cost_a_first
            where = _files_text(pair.files)
            if mine < theirs:
                sentences.append(
                    f"Land {names[0]}'s branch first; {names[1]} then rebases over {where}. "
                    f"The other order leaves {members[first].user_id} more to resolve "
                    f"({_score(theirs)} vs {_score(mine)})."
                )
            else:
                sentences.append(
                    f"{names[0]} and {names[1]} overlap in {where}: either order leaves the same to "
                    f"resolve, so the older work ({members[first].user_id}'s) goes first."
                )
        else:
            sentences.append(f"Land {', then '.join(names)}.")
    if any(len(g) > 2 for g in groups.values()):
        sentences.append(f"Rebase work in this order: {plan.cost} (worst order: {plan.worst_cost}).")
    loners = [members[x].user_id for x in order if x not in group_of]
    if loners:
        sentences.append(f"{', '.join(loners)} overlap{'s' if len(loners) == 1 else ''} nobody: any time.")
    return " ".join(sentences)


def plan_room(
    updates: list[PendingUpdate], repo_id: str = "", budget: int = MAX_FILE_COMPARISONS
) -> list[MergePlan]:
    """Plans for every repo with pending reports (or just repo_id), in repo
    order, sharing budget shared-file comparisons between them."""
    by_repo: dict[str, list[PendingUpdate]] = {}
    for update in updates:
        if repo_id and update.repo_id != repo_id:
            continue
        by_repo.setdefault(update.repo_id, []).append(update)
    if repo_id and repo_id not in by_repo:
        return [plan_repo([], repo_id, budget)]
    plans: list[MergePlan] = []
    for key in sorted(by_repo):
        plan, used = _plan_repo(by_repo[key], key, budget)
        plans.append(plan)
        budget -= used
    return plans
