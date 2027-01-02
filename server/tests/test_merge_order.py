"""Merge order advice, the pure part (server/merge_order.py): pairwise
overlap at symbol, line and file level, the asymmetric rebase cost, the
order of N members and the reasons given, e2e hashes, and determinism."""

from __future__ import annotations

import itertools
import random
from typing import Any, Optional

import pytest

try:
    from server import merge_order as mo
    from server.models import PendingFile, PendingUpdate
except ImportError:  # Render rootDir=server
    import merge_order as mo  # type: ignore[no-redef]
    from models import PendingFile, PendingUpdate  # type: ignore[no-redef]

ROOM = "server/room.py"


def report(
    user: str,
    *files: dict[str, Any],
    since: float = 100.0,
    base_rev: str = "c0ffee",
    repo_id: str = "repo",
    online: bool = True,
    truncated: bool = False,
    branch: Optional[str] = None,
    e2e: str = "",
) -> PendingUpdate:
    return PendingUpdate(
        user_id=user,
        repo_id=repo_id,
        branch=f"feat/{user}" if branch is None else branch,
        base="origin/main",
        base_rev=base_rev,
        files=[PendingFile(since=since, **f) for f in files],
        timestamp=since,
        online=online,
        truncated=truncated,
        e2e=e2e,
    )


def f(path: str, symbols: tuple[str, ...] = (), lines: tuple[tuple[int, int], ...] = ()) -> dict[str, Any]:
    return {"path": path, "symbols": list(symbols), "line_ranges": list(lines)}


def order(plan: Any) -> list[str]:
    return [step.user_id for step in plan.steps]


def only_pair(plan: Any) -> Any:
    assert len(plan.pairs) == 1
    return plan.pairs[0]


# --- pairwise overlap -------------------------------------------------------------


def test_shared_symbols_are_a_symbol_overlap_weighted_per_definition() -> None:
    plan = mo.plan_repo(
        [
            report("alice", f(ROOM, ("Room.check_edit", "Room.join", "helper"))),
            report("bob", f(ROOM, ("Room.check_edit", "Room.join"))),
        ]
    )
    pair = only_pair(plan)
    (overlap,) = pair.files
    assert overlap.scope == "symbol"
    assert overlap.symbols == ["Room.check_edit", "Room.join"]
    assert overlap.weight == pair.score == 2.0
    # Each order's cost is the other side's share of that weight, doubled.
    assert pair.cost_a_first + pair.cost_b_first == pytest.approx(4.0, abs=0.002)


def test_disjoint_symbols_merge_cleanly() -> None:
    plan = mo.plan_repo([report("alice", f(ROOM, ("a",))), report("bob", f(ROOM, ("b",)))])
    pair = only_pair(plan)
    assert pair.files[0].scope == "disjoint"
    assert pair.score == pair.cost_a_first == pair.cost_b_first == 0
    assert "rebase cleanly" in pair.summary
    # Nobody conflicts: no ordered group, both land any time.
    assert all(step.group == -1 for step in plan.steps)
    assert plan.summary == "Unpushed work shares files only in different places: land in any order."
    assert all("different places" in step.reason for step in plan.steps)


def test_disjoint_symbols_with_literally_overlapping_lines_still_collide() -> None:
    plan = mo.plan_repo(
        [
            report("alice", f(ROOM, ("a",), ((10, 20),))),
            report("bob", f(ROOM, ("b",), ((15, 30),))),
        ]
    )
    overlap = only_pair(plan).files[0]
    assert (overlap.scope, overlap.lines) == ("lines", 6)


def test_only_the_import_block_shared_is_a_light_overlap() -> None:
    plan = mo.plan_repo(
        [
            report("alice", f(ROOM, ("<imports>", "a"))),
            report("bob", f(ROOM, ("<imports>", "b"))),
        ]
    )
    overlap = only_pair(plan).files[0]
    assert overlap.scope == "imports"
    assert overlap.weight == 0.25


def test_imports_add_to_a_symbol_overlap() -> None:
    plan = mo.plan_repo([report("alice", f(ROOM, ("<imports>", "a"))), report("bob", f(ROOM, ("<imports>", "a")))])
    overlap = only_pair(plan).files[0]
    assert (overlap.scope, overlap.symbols, overlap.weight) == ("symbol", ["a"], 1.25)


def test_line_ranges_decide_without_symbols_weighted_by_overlap_size() -> None:
    small = mo.plan_repo([report("a", f("notes.md", lines=((1, 10),))), report("b", f("notes.md", lines=((10, 12),)))])
    big = mo.plan_repo([report("a", f("notes.md", lines=((1, 60),))), report("b", f("notes.md", lines=((1, 60),)))])
    s, b = only_pair(small).files[0], only_pair(big).files[0]
    assert (s.scope, s.lines) == ("lines", 1)
    assert (b.scope, b.lines) == ("lines", 60)
    assert s.weight == 0.55
    assert b.weight == 3.0  # capped
    assert b.weight > s.weight


def test_adjacent_hunks_conflict_distant_ones_do_not() -> None:
    adjacent = mo.plan_repo([report("a", f("x.md", lines=((1, 5),))), report("b", f("x.md", lines=((6, 9),)))])
    distant = mo.plan_repo([report("a", f("x.md", lines=((1, 5),))), report("b", f("x.md", lines=((40, 45),)))])
    assert only_pair(adjacent).files[0].scope == "lines"
    assert only_pair(distant).files[0].scope == "disjoint"


def test_line_ranges_compare_only_on_the_same_base_commit() -> None:
    plan = mo.plan_repo(
        [
            report("a", f("x.md", lines=((1, 5),)), base_rev="aaa"),
            report("b", f("x.md", lines=((40, 45),)), base_rev="bbb"),
        ]
    )
    assert only_pair(plan).files[0].scope == "file"
    unknown = mo.plan_repo(
        [report("a", f("x.md", lines=((1, 5),)), base_rev=""), report("b", f("x.md", lines=((40, 45),)), base_rev="")]
    )
    assert only_pair(unknown).files[0].scope == "file"


def test_no_detail_falls_back_to_the_whole_file() -> None:
    plan = mo.plan_repo([report("a", f("x.md")), report("b", f("x.md", ("s",)))])
    overlap = only_pair(plan).files[0]
    assert (overlap.scope, overlap.weight) == ("file", 1.0)


def test_config_files_are_judged_whole_whatever_they_name() -> None:
    plan = mo.plan_repo(
        [
            report("a", f("package.json", ("dependencies",), ((1, 2),))),
            report("b", f("package.json", ("scripts",), ((40, 41),))),
        ]
    )
    assert only_pair(plan).files[0].scope == "file"


def test_files_only_one_side_changes_are_not_overlaps() -> None:
    plan = mo.plan_repo([report("a", f("x.py", ("s",)), f("y.py")), report("b", f("x.py", ("s",)), f("z.py"))])
    assert [o.path for o in only_pair(plan).files] == ["x.py"]


# --- the asymmetric cost and the order of two ------------------------------------------


def test_the_bigger_change_lands_first_and_the_smaller_rebases() -> None:
    """The issue's example: alice rewrote most of Room.check_edit, bob
    touched a few lines of it."""
    alice = report("alice", f(ROOM, ("Room.check_edit",), ((100, 160),)), since=500.0)
    bob = report("bob", f(ROOM, ("Room.check_edit",), ((120, 125),)), since=100.0)
    for updates in ([alice, bob], [bob, alice]):
        plan = mo.plan_repo(updates)
        assert order(plan) == ["alice", "bob"]
    pair = only_pair(plan)
    assert (pair.a, pair.b) == ("bob", "alice")  # oldest work first in pairs
    assert pair.cost_b_first < pair.cost_a_first
    assert plan.summary.startswith(
        "Land alice's branch first; bob then rebases over server/room.py (Room.check_edit). "
        "The other order leaves alice more to resolve"
    )
    first, second = plan.steps
    assert first.reason == "Land first: bob then rebases onto it."
    assert (first.cost, first.rebase_onto) == (0, [])
    assert second.rebase_onto == ["alice"]
    assert second.cost == pair.cost_b_first
    assert second.reason == "Then rebase onto alice in server/room.py (Room.check_edit), and land."
    assert plan.cost == second.cost
    assert plan.worst_cost == pair.cost_a_first
    assert plan.exact


def test_symbol_counts_size_the_sides_without_line_ranges() -> None:
    plan = mo.plan_repo(
        [
            report("small", f(ROOM, ("shared",)), since=1.0),
            report("large", f(ROOM, ("shared", "x", "y", "z")), since=2.0),
        ]
    )
    assert order(plan) == ["large", "small"]


def test_an_even_overlap_lands_the_older_work_first() -> None:
    plan = mo.plan_repo([report("zed", f(ROOM, ("s",)), since=50.0), report("amy", f(ROOM, ("s",)), since=90.0)])
    assert order(plan) == ["zed", "amy"]
    assert "either order leaves the same to resolve" in plan.summary
    # Equal age: the user id decides.
    tied = mo.plan_repo([report("zed", f(ROOM, ("s",))), report("amy", f(ROOM, ("s",)))])
    assert order(tied) == ["amy", "zed"]


def test_since_is_the_oldest_file_of_a_report() -> None:
    old = PendingUpdate(
        user_id="zed",
        repo_id="repo",
        files=[PendingFile(path="a.py", symbols=["s"], since=900.0), PendingFile(path="b.py", since=10.0)],
        timestamp=1000.0,
    )
    plan = mo.plan_repo([report("amy", f("a.py", ("s",)), since=500.0), old])
    assert order(plan) == ["zed", "amy"]


# --- N members ---------------------------------------------------------------------------


def _brute_force_best(plan_updates: list[PendingUpdate]) -> float:
    plan = mo.plan_repo(plan_updates)
    costs = {(p.a, p.b): p.cost_a_first for p in plan.pairs}
    costs.update({(p.b, p.a): p.cost_b_first for p in plan.pairs})
    users = [s.user_id for s in plan.steps]
    best = min(
        sum(costs.get((x, y), 0) for i, x in enumerate(perm) for y in perm[i + 1 :])
        for perm in itertools.permutations(users)
    )
    return best


def test_three_members_in_a_chain_are_ordered_to_minimise_total_rebase_work() -> None:
    # carol's big rewrite overlaps both; alice and bob overlap each other a little.
    updates = [
        report("alice", f("a.py", ("x",), ((1, 5),)), f("b.py", ("y",), ((1, 2),)), since=1.0),
        report("bob", f("b.py", ("y",), ((1, 30),)), f("c.py", ("z",), ((1, 3),)), since=2.0),
        report("carol", f("a.py", ("x",), ((1, 80),)), f("c.py", ("z",), ((1, 90),)), since=3.0),
    ]
    plan = mo.plan_repo(updates)
    assert order(plan) == ["carol", "bob", "alice"]
    assert plan.cost == pytest.approx(_brute_force_best(updates), abs=0.003)
    assert plan.worst_cost > plan.cost
    assert {s.group for s in plan.steps} == {0}
    assert plan.steps[2].rebase_onto == ["carol", "bob"]
    assert plan.summary.startswith("Land carol, then bob, then alice.")
    assert f"Rebase work in this order: {plan.cost}" in plan.summary


def test_independent_groups_are_ordered_separately_and_loners_go_last() -> None:
    updates = [
        report("lone", f("docs/readme.md"), since=0.0),
        report("a1", f("a.py", ("s",), ((1, 50),)), since=1.0),
        report("a2", f("a.py", ("s",), ((1, 2),)), since=2.0),
        report("b1", f("b.py", ("t",), ((1, 2),)), since=3.0),
        report("b2", f("b.py", ("t",), ((1, 50),)), since=4.0),
    ]
    plan = mo.plan_repo(updates)
    assert order(plan) == ["a1", "a2", "b2", "b1", "lone"]
    assert [s.group for s in plan.steps] == [0, 0, 1, 1, -1]
    assert plan.steps[-1].reason == "Overlaps nobody's unpushed work: lands cleanly at any time."
    assert "lone overlaps nobody: any time." in plan.summary


@pytest.mark.parametrize("seed", range(12))
def test_random_rooms_match_brute_force(seed: int) -> None:
    rng = random.Random(seed)
    paths = ["a.py", "b.py", "c.py", "d.md"]
    names = ["f1", "f2", "f3"]
    updates = []
    for index in range(rng.randint(2, 6)):
        files = []
        for path in rng.sample(paths, rng.randint(1, 3)):
            start = rng.randint(1, 50)
            files.append(
                f(
                    path,
                    tuple(rng.sample(names, rng.randint(0, 2))) if path.endswith(".py") else (),
                    ((start, start + rng.randint(0, 40)),),
                )
            )
        updates.append(report(f"u{index}", *files, since=float(rng.randint(0, 5))))
    plan = mo.plan_repo(updates)
    assert plan.exact
    assert plan.cost == pytest.approx(_brute_force_best(updates), abs=0.01)
    assert plan.cost <= plan.worst_cost
    assert sorted(order(plan)) == sorted(u.user_id for u in updates)


def test_a_large_group_is_ordered_greedily_and_says_so() -> None:
    count = mo.EXACT_LIMIT + 3
    updates = [
        report(f"u{index:02d}", f(ROOM, ("shared",), ((1, 1 + index * 7),)), since=float(index))
        for index in range(count)
    ]
    plan = mo.plan_repo(updates)
    assert not plan.exact
    # Bigger changes first: the greedy pass finds the obvious order.
    assert order(plan) == [f"u{index:02d}" for index in reversed(range(count))]
    assert plan.cost <= plan.worst_cost


def test_members_beyond_the_cap_are_listed_but_not_ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mo, "MAX_MEMBERS", 2)
    plan = mo.plan_repo(
        [report("a", f("x.py"), since=1.0), report("b", f("x.py"), since=2.0), report("c", f("x.py"), since=3.0)]
    )
    assert order(plan) == ["a", "b", "c"]
    assert plan.steps[-1].reason.startswith("Not ordered")
    assert all(p.a != "c" and p.b != "c" for p in plan.pairs)


# --- reasons, flags and edge cases ---------------------------------------------------------


def test_no_reports_and_no_overlap() -> None:
    assert mo.plan_repo([]).summary == "No unpushed work is reported in this repo."
    assert mo.plan_repo([report("a")]).steps == []  # an empty report is no report
    plan = mo.plan_repo([report("a", f("x.py")), report("b", f("y.py"))])
    assert plan.pairs == []
    assert plan.summary == "Nobody's unpushed work overlaps: land in any order."


def test_offline_and_truncated_reports_are_flagged() -> None:
    plan = mo.plan_repo(
        [
            report("gone", f(ROOM, ("s", "t", "u")), online=False, truncated=True, since=1.0),
            report("here", f(ROOM, ("s",)), since=2.0),
        ]
    )
    first = plan.steps[0]
    assert (first.user_id, first.online, first.truncated) == ("gone", False, True)
    assert "cut short" in first.reason
    assert "gone (offline)" in plan.summary


def test_pairs_list_the_heaviest_files_first_and_the_reason_names_three() -> None:
    files_a = [f(f"m{index}.py", ("s",)) for index in range(5)] + [f("big.py", ("p", "q", "r"))]
    files_b = [f(f"m{index}.py", ("s",)) for index in range(5)] + [f("big.py", ("p", "q", "r"))]
    plan = mo.plan_repo([report("a", *files_a), report("b", *files_b)])
    pair = only_pair(plan)
    assert pair.files[0].path == "big.py"
    assert "and 3 more files" in pair.summary


def test_many_symbols_are_abbreviated_in_text() -> None:
    names = ("a", "b", "c", "d", "e")
    plan = mo.plan_repo([report("x", f(ROOM, names), since=1.0), report("y", f(ROOM, names), since=2.0)])
    assert "server/room.py (a, b, c +2)" in plan.summary


def test_plan_room_groups_by_repo_and_filters() -> None:
    updates = [
        report("a", f("x.py"), repo_id="r2"),
        report("b", f("x.py"), repo_id="r2"),
        report("c", f("x.py"), repo_id="r1"),
    ]
    plans = mo.plan_room(updates)
    assert [p.repo_id for p in plans] == ["r1", "r2"]
    assert [len(p.pairs) for p in plans] == [0, 1]
    (only,) = mo.plan_room(updates, "r2")
    assert only.repo_id == "r2" and len(only.steps) == 2
    (missing,) = mo.plan_room(updates, "nope")
    assert missing.steps == [] and missing.repo_id == "nope"


# --- e2e: hashes only ------------------------------------------------------------------------


def test_hashed_names_give_the_same_order_and_the_text_names_only_hashes() -> None:
    clear = [
        report("alice", f(ROOM, ("Room.check_edit",), ((100, 160),)), since=5.0),
        report("bob", f(ROOM, ("Room.check_edit",), ((120, 125),)), since=1.0),
    ]
    token = {ROOM: "h:" + "1" * 32, "Room.check_edit": "h:" + "2" * 32}
    hashed = [
        report(
            "alice",
            f(token[ROOM], (token["Room.check_edit"],), ((100, 160),)),
            since=5.0,
            base_rev="h:" + "3" * 32,
            branch="h:" + "4" * 32,
            e2e="3.blob-a",
        ),
        report(
            "bob",
            f(token[ROOM], (token["Room.check_edit"],), ((120, 125),)),
            since=1.0,
            base_rev="h:" + "3" * 32,
            branch="h:" + "5" * 32,
            e2e="3.blob-b",
        ),
    ]
    plain, secret = mo.plan_repo(clear), mo.plan_repo(hashed)
    assert order(plain) == order(secret)
    assert plain.cost == secret.cost
    assert [s.e2e for s in secret.steps] == ["3.blob-a", "3.blob-b"]
    for text in [secret.summary, *(s.reason for s in secret.steps), *(p.summary for p in secret.pairs)]:
        assert ROOM not in text and "Room.check_edit" not in text
    assert token[ROOM] in secret.summary
    # Swapping every token back gives the cleartext wording exactly.
    revealed = secret.summary
    for name, value in token.items():
        revealed = revealed.replace(value, name)
    assert revealed == plain.summary


def test_hashed_config_files_without_detail_are_judged_whole() -> None:
    """The daemon sends always-warn files with no symbols or lines in an e2e
    room (the relay cannot read their names); they then count as files."""
    plan = mo.plan_repo([report("a", f("h:" + "a" * 32)), report("b", f("h:" + "a" * 32))])
    assert only_pair(plan).files[0].scope == "file"


# --- determinism -----------------------------------------------------------------------------


def test_input_order_never_changes_the_answer() -> None:
    updates = [
        report("a", f("x.py", ("s", "t"), ((1, 9),)), f("y.md", lines=((3, 4),)), since=3.0),
        report("b", f("x.py", ("s",), ((2, 3),)), since=3.0),
        report("c", f("y.md", lines=((1, 30),)), f("x.py", ("t",), ((5, 40),)), since=1.0),
        report("d", f("z.py"), since=2.0),
    ]
    reference = mo.plan_repo(updates).model_dump()
    rng = random.Random(7)
    for _ in range(10):
        shuffled = updates[:]
        rng.shuffle(shuffled)
        for update in shuffled:
            rng.shuffle(update.files)
        assert mo.plan_repo(shuffled).model_dump() == reference


def test_helpers() -> None:
    assert mo.lines_overlap(((1, 5),), ((5, 9),)) == 1
    assert mo.lines_overlap(((1, 5),), ((7, 9),)) is None
    assert mo.lines_overlap(((1, 5),), ((6, 9),)) == 1
    assert mo.lines_overlap(((1, 5),), ((6, 9),), 0) is None
    assert mo.lines_overlap(((1, 10), (20, 30)), ((5, 25),)) == 12


def test_a_later_step_with_nothing_above_to_rebase_onto_says_so() -> None:
    plan = mo.plan_repo(
        [
            report("alice", f(ROOM, ("Room.check_edit",), ((100, 160),)), since=1.0),
            report("bob", f(ROOM, ("Room.check_edit",), ((120, 125),)), f("web/a.ts", lines=((1, 4),)), since=2.0),
            report("carol", f("web/a.ts", lines=((1, 30),)), since=3.0),
        ]
    )
    assert order(plan) == ["alice", "carol", "bob"]
    assert plan.steps[1].reason == "Land next (nothing above conflicts with it): bob then rebases onto it."
    assert plan.steps[2].rebase_onto == ["alice", "carol"]
    assert plan.steps[2].reason == (
        "Then rebase onto alice in server/room.py (Room.check_edit); carol in web/a.ts (4 overlapping lines), and land."
    )
