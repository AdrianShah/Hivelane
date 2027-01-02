"""The GitHub mirror: one issue per task, never two, from one machine, and
nothing at all unless the person's choice still holds."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from hivelane import config, github_mirror
from hivelane.github_mirror import LOCK_LABEL, SETTLE_SECONDS, Gh, GhError, Setting
from hivelane.tests.github_fakes import KEY, REPO, REPO_ID, SETTING, Clock, FakeGitHub, FakeRoom, Machine, timeout


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def room() -> FakeRoom:
    return FakeRoom()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def machines(
    github: FakeGitHub, room: FakeRoom, clock: Clock, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., Machine]]:
    made: list[Machine] = []

    def make(name: str = "ada", **options: Any) -> Machine:
        made.append(Machine(github, room, clock, tmp_path / name, monkeypatch, **options))
        return made[-1]

    yield make
    for machine in made:
        machine.mirror.stop()


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- a task's life on GitHub ---------------------------------------------------------


def test_a_task_becomes_one_labelled_issue_and_follows_the_task(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        ada = machines()
        task = room.add(title="Add login", body="With sessions.", areas=["api"], landing="pr")
        status = await ada.tick()
        assert (status["mirrored"], status["problem"]) == (1, "")
        issue = github.issues[1]
        assert issue["title"] == "Add login"
        assert issue["labels"] == [{"name": "hivelane"}]
        assert "**Status:** Open" in issue["body"] and "With sessions." in issue["body"] and "api" in issue["body"]
        assert room.links == [("T1", 1)] and task["issue"] == 1

        task.update(status="claimed", claimer="sam")
        await ada.tick()
        assert "In progress" in issue["body"] and "sam" not in issue["body"]

        task.update(status="done", pr=12)
        await ada.tick()
        assert issue["state"] == "open"
        assert "not on the shared branch yet" in issue["body"] and "**Pull request:** #12" in issue["body"]

        task.update(landed=True)
        await ada.tick()
        assert (issue["state"], issue["state_reason"]) == ("closed", "completed")
        assert "**Status:** Landed" in issue["body"]
        assert github.creates() == 1 and len(room.links) == 1

    run(scenario())


def test_cancelled_closes_as_not_planned(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        task = room.add()
        await ada.tick()
        task["status"] = "cancelled"
        await ada.tick()
        assert (github.issues[1]["state"], github.issues[1]["state_reason"]) == ("closed", "not_planned")

    run(scenario())


def test_nothing_changed_means_no_request_to_github(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        task = room.add()
        await ada.tick()
        before = len(github.calls)
        task["lease_until"] = 5.0  # not something that is published
        for _ in range(5):
            await ada.tick()
        assert len(github.calls) == before

    run(scenario())


def test_plan_steps_drafts_other_repos_and_old_work_are_not_published(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add(source="agent_plan", status="claimed")
        draft = room.add(draft=True)
        room.add(repo_id="another-repo")
        room.add(status="done")
        room.add(status="cancelled")
        await ada.tick()
        assert not github.issues
        draft["draft"] = False  # the brief was started
        await ada.tick()
        assert [i["title"] for i in github.issues.values()] == ["Task 2"]

    run(scenario())


def test_work_that_ends_before_its_issue_is_made_still_shows(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        github.before = lambda method, path: (503, {}) if method == "POST" and path.endswith("/issues") else None
        task = room.add()
        await ada.tick()
        github.before = None
        task["status"] = "done"
        ada.clock.now += 200
        await ada.tick()
        assert github.issues[1]["state"] == "closed"

    run(scenario())


# --- never twice --------------------------------------------------------------------------


def test_an_issue_whose_answer_never_came_is_found_not_made_again(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        github.after = lambda method, path: timeout() if method == "POST" and path.endswith("/issues") else None
        status = await ada.tick()
        assert len(github.issues) == 1 and status["mirrored"] == 0 and "in time" in status["problem"]
        github.after = None
        github.unlisted = {1}
        ada.start()  # and the daemon died too
        await ada.tick()
        clock.now += SETTLE_SECONDS - 5
        await ada.tick()
        assert github.creates() == 1  # too early to trust GitHub's list
        github.unlisted = set()
        clock.now += SETTLE_SECONDS + 1
        status = await ada.tick()
        assert github.creates() == 1 and status["mirrored"] == 1
        assert room.tasks[0]["issue"] == 1

    run(scenario())


def test_an_attempt_that_never_arrived_is_made_again_after_looking(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        github.before = lambda method, path: timeout() if method == "POST" and path.endswith("/issues") else None
        await ada.tick()
        assert not github.issues
        github.before = None
        clock.now += SETTLE_SECONDS + 1
        await ada.tick()
        assert len(github.issues) == 1

    run(scenario())


def test_losing_the_state_file_and_the_link_costs_no_duplicate(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.link_ok = False
        room.add()
        room.add()
        await ada.tick()
        state = next((ada.home / "github-mirror").glob("*.json"))
        saved = json.loads(state.read_text())
        state.write_text(json.dumps({"owner": saved["owner"], "repo": saved["repo"]}))
        ada.start()
        status = await ada.tick()
        assert len(github.issues) == 2 and status["mirrored"] == 2

    run(scenario())


def test_a_list_too_long_to_read_creates_nothing_and_says_so(
    machines: Any, github: FakeGitHub, room: FakeRoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_mirror, "PAGE_SIZE", 2)
    monkeypatch.setattr(github_mirror, "MAX_PAGES", 2)

    async def scenario() -> None:
        for number in range(1, 5):
            github.issues[number] = {
                "number": number,
                "title": "x",
                "body": "",
                "state": "open",
                "labels": [{"name": "hivelane"}],
            }
        github.next = 5
        room.add()
        status = await machines().tick()
        assert github.creates() == 0 and "too many" in status["problem"]

    run(scenario())


def test_a_refused_link_is_tried_later_not_in_a_loop(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.link_ok = False
        room.add()
        for _ in range(4):
            await ada.tick()
        assert room.links == [("T1", 1)]
        room.link_ok = True
        clock.now += 601
        await ada.tick()
        assert room.tasks[0]["issue"] == 1 and github.creates() == 1

    run(scenario())


def test_a_restored_task_keeps_its_issue(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    """The room lost its tasks and a member gave them back: a new creation
    time, the same issue number."""

    async def scenario() -> None:
        ada = machines()
        room.add()
        await ada.tick()
        room.tasks[0].update(created_at=1_800_000_500.0, status="claimed")
        await ada.tick()
        assert github.creates() == 1 and "In progress" in github.issues[1]["body"] and not github.comments

    run(scenario())


def test_a_reused_task_id_is_a_new_task(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        await ada.tick()
        room.tasks.clear()  # the relay restarted
        room.add(title="Something else", created_at=1_800_000_500.0)
        await ada.tick()
        assert [i["title"] for i in github.issues.values()] == ["Task 1", "Something else"]

    run(scenario())


# --- one machine ------------------------------------------------------------------------------


def test_two_machines_turned_on_at_once_make_each_issue_once(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada, bob = machines("ada"), machines("bob")
        room.link_ok = False  # they cannot even learn it from the room
        room.add()
        first, second = await ada.tick(), await bob.tick()
        assert (first["held"], second["held"]) == (False, True)
        assert "octo's machine already mirrors" in second["problem"]
        room.add()
        await bob.tick()
        await ada.tick()
        assert github.creates() == 2 and len(github.issues) == 2

    run(scenario())


def test_the_loser_of_a_tie_for_the_label_writes_nothing(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()

        def other_was_first(method: str, path: str) -> None:
            if method == "POST" and path.endswith("/labels"):
                github.labels[LOCK_LABEL] = {
                    "name": LOCK_LABEL,
                    "description": "Hivelane mirror " + "b" * 16 + " run by bob",
                }

        github.before = other_was_first
        status = await ada.tick()
        assert status["held"] and "bob's machine" in status["problem"] and not github.issues

    run(scenario())


def test_a_take_over_waits_then_adopts_what_the_other_machine_made(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada, bob = machines("ada"), machines("bob")
        room.link_ok = False
        room.add()
        await ada.tick()
        room.add()
        report = await bob.op("sync", take_over=True)
        assert not report["held"] and github.creates() == 1  # nothing made while ada may be mid-request
        status = await ada.tick()  # ada looks before the next issue, and stops
        assert status["held"] and github.creates() == 1
        clock.now += SETTLE_SECONDS + 1
        await bob.tick()
        assert github.creates() == 2 and len(github.issues) == 2

    run(scenario())


def test_two_daemons_on_one_machine_do_not_both_write(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        first, second = machines("ada"), machines("ada")
        room.add()
        await first.tick()
        status = await second.tick()
        assert "another Hivelane daemon" in status["problem"] and github.creates() == 1

    run(scenario())


def test_off_stops_before_the_next_write_and_frees_the_repo(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        room.add()

        def off_after_the_first(method: str, path: str) -> None:
            if method == "POST" and path.endswith("/issues"):
                github_mirror.turn_off(REPO_ID)

        github.after = off_after_the_first
        assert (await ada.tick())["on"] is False
        assert github.creates() == 1
        assert await ada.op("off") == {"ok": True, "released": True}
        assert LOCK_LABEL not in github.labels
        github.after = None
        bob = machines("bob")
        assert not (await bob.tick())["held"]
        assert len(github.issues) == 2

    run(scenario())


def test_off_leaves_another_machines_lock_alone(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada, bob = machines("ada"), machines("bob")
        await ada.tick()
        await bob.tick()
        bob.use()
        assert (await bob.op("off"))["reason"] == "still_on"  # only the person's CLI removes the choice
        github_mirror.turn_off(REPO_ID)
        assert (await bob.op("off"))["released"] is False
        assert LOCK_LABEL in github.labels

    run(scenario())


# --- the person's choice still holds -------------------------------------------------------------


def test_off_does_nothing_at_all(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines(on=False)
        room.add()
        assert (await ada.tick())["on"] is False
        assert (await ada.op("sync")) == {"ok": False, "reason": "off"}
        assert not github.argv

    run(scenario())


@pytest.mark.parametrize("encrypted", [{"e2e_key": object()}, {"settings": SimpleNamespace(e2e=True)}])
def test_an_encrypted_room_is_never_mirrored(machines: Any, github: FakeGitHub, room: FakeRoom, encrypted: Any) -> None:
    async def scenario() -> None:
        ada = machines()
        vars(ada.conn).update(encrypted)
        room.add()
        assert "encrypted" in (await ada.tick())["problem"]
        assert (await ada.op("check")) == {"ok": False, "reason": "encrypted"}
        assert not github.argv

    run(scenario())


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"visibility": "public", "private": False}, "is public now"),
        ({"id": 78}, "is not the repo"),
        ({"has_issues": False}, "issues are turned off"),
        ({"archived": True}, "archived"),
        ({"permissions": {"push": False}}, "write access"),
    ],
)
def test_a_repo_that_is_not_what_was_agreed_gets_nothing(
    machines: Any, github: FakeGitHub, room: FakeRoom, change: Any, said: str
) -> None:
    async def scenario() -> None:
        github.repo.update(change)
        room.add()
        assert said in (await machines().tick())["problem"]
        assert not github.writes

    run(scenario())


def test_a_repo_made_public_later_stops_the_mirror(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        await ada.tick()
        github.repo.update(visibility="public", private=False)
        clock.now += github_mirror.RECHECK_SECONDS + 1
        room.add()
        assert "is public now" in (await ada.tick())["problem"]
        assert github.creates() == 1

    run(scenario())


def test_the_choice_is_personal_and_one_per_repo(tmp_path: Any) -> None:
    github_mirror.turn_on(KEY, SETTING)
    other = github_mirror.setting_key("wss://relay.test/ws/", "abcd-efgh", REPO_ID)
    github_mirror.turn_on(other, Setting(REPO, 77, "public"))
    assert github_mirror.load_settings() == {other: Setting(REPO, 77, "public")}
    assert github_mirror.turn_off(REPO_ID) and not github_mirror.load_settings()
    assert not github_mirror.turn_off(REPO_ID)
    (tmp_path / ".hivelane.toml").write_text('room = "ABC"\ngithub_mirror = {}\n')
    with pytest.raises(config.ConfigFileError, match="github_mirror must never be in the committed"):
        config.load_config(tmp_path)


def test_unreadable_entries_mean_off() -> None:
    good = {"repo": REPO, "id": 77, "visibility": "private"}
    assert len(github_mirror.parse_table({KEY: good})) == 1
    for bad in ({**good, "repo": "github.com/../x y"}, {**good, "visibility": "?"}, {**good, "id": "77"}, "on", {}):
        assert github_mirror.parse_table({KEY: bad}) == {}


# --- issues other people wrote -----------------------------------------------------------------------


def _imported(room: FakeRoom, github: FakeGitHub) -> dict[str, Any]:
    github.issues[5] = {
        "number": 5,
        "title": "Crash",
        "body": "it crashes",
        "state": "open",
        "labels": [{"name": "bug"}],
    }
    return room.add(title="#5 Crash", body="https://github.com/acme/app/issues/5\n\nit crashes")


def test_an_imported_task_keeps_its_issue_and_gets_one_comment(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        ada = machines()
        task = _imported(room, github)
        await ada.tick()
        assert room.links == [("T1", 5)] and not github.comments
        task["status"] = "claimed"
        await ada.tick()
        task.update(status="done", pr=9)
        await ada.tick()
        assert github.creates() == 0
        assert (github.issues[5]["body"], github.issues[5]["state"]) == ("it crashes", "open")
        assert len(github.comments) == 1
        body = next(iter(github.comments.values()))["body"]
        assert "**Status:** Finished" in body and "#9" in body and "Crash" not in body

    run(scenario())


def test_a_comment_whose_answer_never_came_is_found(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        _imported(room, github)["status"] = "claimed"
        github.after = lambda method, path: timeout() if method == "POST" and path.endswith("/comments") else None
        await ada.tick()
        github.after = None
        assert len(github.comments) == 1
        # Someone copied the hidden marker into their own comment.
        forged = {"id": 1, "issue": 5, "body": next(iter(github.comments.values()))["body"], "user": {"login": "eve"}}
        github.comments = {1: forged, **github.comments}
        ada.start()
        clock.now += 200
        await ada.tick()
        assert len(github.comments) == 2

    run(scenario())


def test_a_number_a_member_linked_by_hand_is_never_overwritten(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        github.issues[3] = {"number": 3, "title": "Mine", "body": "precious", "state": "open", "labels": []}
        room.add(issue=3, status="claimed")
        room.add(issue=4)  # no such issue
        await machines().tick()
        assert (github.issues[3]["title"], github.issues[3]["body"]) == ("Mine", "precious")
        assert len(github.comments) == 1 and github.creates() == 0

    run(scenario())


def test_a_marker_copied_into_a_strangers_issue_is_ignored(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        task = room.add()
        marker = f"<!-- hivelane-task:{github_mirror.task_key(task)} -->"
        github.issues[1] = {"number": 1, "title": "x", "body": marker, "state": "open", "labels": []}
        github.next = 2
        await machines().tick()
        assert github.creates() == 1 and github.issues[1]["title"] == "x"

    run(scenario())


def test_a_whole_room_task_linked_in_another_repo_is_left_alone(
    machines: Any, github: FakeGitHub, room: FakeRoom
) -> None:
    async def scenario() -> None:
        github.issues[3] = {"number": 3, "title": "Unrelated", "body": "", "state": "open", "labels": []}
        room.add(repo_id="", issue=3, status="claimed")
        await machines().tick()
        assert not github.comments and github.creates() == 0

    run(scenario())


# --- pace and trouble ---------------------------------------------------------------------------------


def test_writes_are_spaced_and_a_rate_limit_is_respected(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock
) -> None:
    async def scenario() -> None:
        ada = machines()
        for _ in range(25):
            room.add()
        start = clock.now
        await ada.tick()
        assert len(github.issues) == 25
        assert clock.now - start >= 25 * github_mirror.WRITE_GAP_SECONDS

        room.add()
        github.before = lambda method, path: (403, {"_headers": {"Retry-After": "900"}}) if method == "POST" else None
        status = await ada.tick()
        assert "slow down" in status["problem"] and status["retry_in"] == 900
        github.before = None
        calls = len(github.calls)
        clock.now += 800
        await ada.tick()
        await ada.op("sync")  # asking by hand does not jump the queue
        assert len(github.calls) == calls
        clock.now += 101
        await ada.tick()
        assert len(github.issues) == 26

    run(scenario())


def test_failures_pause_longer_each_time(machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add()
        github.before = lambda method, path: (502, {})
        pauses = []
        for _ in range(9):
            pauses.append((await ada.tick())["retry_in"])
            clock.now += pauses[-1] + 1
        assert pauses[:3] == [60, 120, 240] and pauses[-1] == 3600

    run(scenario())


def test_the_hourly_cap_holds(
    machines: Any, github: FakeGitHub, room: FakeRoom, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_mirror, "MAX_WRITES_PER_HOUR", 5)

    async def scenario() -> None:
        ada = machines()
        for _ in range(8):
            room.add()
        status = await ada.tick()
        assert len(github.writes) == 5 and "within the hour" in status["problem"]
        clock.now += 3601
        await ada.tick()
        assert len(github.issues) == 8

    run(scenario())


def test_one_refused_task_does_not_hold_up_the_others(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        bad = room.add()
        room.add()
        tries = []

        def refuse_first(method: str, path: str) -> Any:
            if method == "POST" and path.endswith("/issues") and github.calls[-1][2]["title"] == "Task 1":
                tries.append(1)
                return 422, {}
            return None

        github.before = refuse_first
        for _ in range(3):
            status = await ada.tick()
        assert [i["title"] for i in github.issues.values()] == ["Task 2"]
        assert len(tries) == 1 and status["problem"] == ""
        bad["title"] = "Better"
        await ada.tick()
        assert len(github.issues) == 2

    run(scenario())


def test_an_issue_deleted_on_github_is_not_made_again(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        task = room.add()
        await ada.tick()
        del github.issues[1]
        for state in ("claimed", "done"):
            task["status"] = state
            await ada.tick()
        assert github.creates() == 1 and not github.issues

    run(scenario())


def test_the_room_being_offline_is_not_a_github_problem(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        ada.conn.offline = True
        room.add()
        assert "offline" in (await ada.tick())["problem"]
        assert not github.calls
        ada.conn.offline = False
        await ada.tick()
        assert len(github.issues) == 1

    run(scenario())


def test_a_slow_gh_does_not_stall_the_loop(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    import time

    async def scenario() -> None:
        ada = machines()
        room.add()
        github.before = lambda method, path: time.sleep(0.05)
        beats = 0
        job = asyncio.create_task(ada.tick())
        while not job.done():
            await asyncio.sleep(0.005)
            beats += 1
        assert beats > 20

    run(scenario())


# --- gh itself -------------------------------------------------------------------------------------------


def test_text_travels_on_stdin_and_never_in_arguments(machines: Any, github: FakeGitHub, room: FakeRoom) -> None:
    async def scenario() -> None:
        ada = machines()
        room.add(title="--hostname evil.test", body="$(touch /tmp/x)", status="claimed")
        await ada.tick()
        assert github.issues[1]["title"] == "--hostname evil.test"
        words = " ".join(" ".join(argv) for argv in github.argv)
        assert "evil" not in words and "touch" not in words

    run(scenario())


def test_gh_failures_are_told_apart() -> None:
    def answer(code: int, out: bytes = b"", err: bytes = b"") -> GhError:
        gh = Gh(run=lambda *a, **k: SimpleNamespace(returncode=code, stdout=out, stderr=err), which=lambda n: "gh")
        with pytest.raises(GhError) as caught:
            gh.api("github.com", "GET", "user")
        return caught.value

    assert "gh auth login" in answer(4).detail
    assert not answer(1, err=b"dial tcp: no route").refused  # the outcome is unknown
    assert not answer(1, b"HTTP/2.0 502 Bad\r\n\r\n").refused
    assert answer(1, err=b"gh: Not Found (HTTP 404)").status == 404
    limited = answer(1, b"HTTP/2.0 403 X\r\nX\r\n\r\n{}", b"You have exceeded a secondary rate limit (HTTP 403)")
    assert limited.limited and limited.refused


def test_a_missing_gh_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_mirror.os.path, "isfile", lambda path: False)
    with pytest.raises(GhError, match="not installed"):
        Gh(run=timeout, which=lambda name: None).api("github.com", "GET", "user")


def test_the_daemon_routes_github_to_the_mirror() -> None:
    """Against the real Daemon, so the seams the fakes stand in for exist."""
    from hivelane.daemon import Daemon

    async def scenario() -> None:
        daemon = Daemon()
        assert await daemon.github.op({"cwd": "/", "op": "status"}) == {"ok": False, "reason": "uncoordinated"}
        for name in ("_all_bindings", "_pending_root", "_connections", "binding_for"):
            assert callable(getattr(daemon, name))
        await daemon.start()
        assert daemon.github._task is not None
        await daemon.aclose()
        assert daemon.github._task is None

    run(scenario())
