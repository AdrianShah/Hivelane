"""scripts/stop_hook_lab.py, driven through its dry run: the lab's own hook
command, started through a shell with sample payloads, no agent involved."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "stop_hook_lab.py"
spec = importlib.util.spec_from_file_location("stop_hook_lab", SCRIPT)
lab_tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab_tool)


@pytest.fixture(autouse=True)
def temp_root(tmp_path, monkeypatch):
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def dry(agent, times=2, wait=0.0, **options):
    lab = lab_tool.create_lab(agent, times, wait, dry_run=True, **options)
    lab_tool.dry_run(lab)
    return lab, lab_tool.summarize(lab_tool.load_lab(lab), lab_tool.read_log(lab))


@pytest.mark.parametrize("agent", list(lab_tool.AGENTS))
def test_dry_run_continues_the_asked_number_of_times_and_then_stops(agent):
    _, summary = dry(agent)
    assert (summary["asked"], summary["continued"], summary["stops"]) == (2, 2, 3)
    assert summary["calls"][-1]["outcome"] == "let it stop"
    assert summary["events"]["session"] == summary["events"]["prompt"] == 1
    assert lab_tool.format_report(summary).startswith("DRY RUN")


@pytest.mark.parametrize(
    "agent, expected",
    [
        ("claude-code", {"decision": "block", "reason": "go"}),
        ("codex", {"decision": "block", "reason": "go"}),
        ("gemini-cli", {"decision": "deny", "reason": "go"}),
        ("cursor", {"followup_message": "go"}),
    ],
)
def test_the_answer_uses_the_agents_own_format(agent, expected):
    assert json.loads(lab_tool.render(agent, "stop", "go")) == expected
    assert json.loads(lab_tool.render(agent, "stop", "")) == {}


def test_timeout_is_written_in_the_agents_own_unit(tmp_path):
    claude = lab_tool.hook_config("claude-code", tmp_path, 45)["hooks"]["Stop"][0]["hooks"][0]
    gemini = lab_tool.hook_config("gemini-cli", tmp_path, 45)["hooks"]["AfterAgent"][0]["hooks"][0]
    assert (claude["timeout"], gemini["timeout"]) == (45, 45000)


def test_a_limit_on_continuing_shows_in_the_report():
    _, summary = dry("cursor", times=5, cap=2)
    assert (summary["asked"], summary["continued"]) == (3, 2)
    assert summary["calls"][-1]["outcome"] == "not continued"


def test_a_wait_is_measured():
    _, summary = dry("codex", times=1, wait=1.2)
    assert summary["calls"][0]["waited"] >= 1.2
    assert summary["longest_wait_then_continued"] >= 1.2


def test_a_hook_that_runs_out_of_time_is_reported_as_such():
    _, summary = dry("claude-code", times=1, wait=20, timeout=5)
    assert [c["outcome"] for c in summary["calls"]] == ["timed out"]
    assert summary["asked"] == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows ends a process without a signal it can catch")
def test_an_interrupted_wait_is_cut_short_and_answers_nothing():
    lab = lab_tool.create_lab("claude-code", 1, 60)
    command, _ = lab_tool.configured("claude-code", "stop", lab / "project")
    hook = subprocess.Popen(command, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    hook.stdin.write(b'{"session_id": "s"}')
    hook.stdin.close()
    deadline = time.monotonic() + 30
    while not any(r["kind"] == "waiting" for r in lab_tool.read_log(lab)):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    os.killpg(hook.pid, signal.SIGTERM)
    assert hook.stdout.read() == b""
    hook.wait(10)
    hook.stdout.close()
    call = lab_tool.summarize(lab_tool.load_lab(lab), lab_tool.read_log(lab))["calls"][0]
    assert (call["outcome"], call["signal"]) == ("cut short", "SIGTERM")


def test_cursor_lab_also_records_what_a_claude_style_stop_hook_receives():
    lab, summary = dry("cursor")
    assert summary["shapes"]["claude-stop"]["ran"] == summary["shapes"]["stop"]["ran"] == 3
    assert "loop_count" in summary["shapes"]["claude-stop"]["fields"]
    # Only watching: it must not answer over the native hook.
    assert lab_tool.run_hook(lab, "claude-stop", '{"conversation_id": "other"}') == ""

    _, summary = dry("cursor", times=1, claude_style=True)
    assert (summary["answers"], summary["asked"], summary["continued"]) == ("claude-stop", 1, 1)


def test_a_turn_the_person_aborted_is_not_continued():
    lab = lab_tool.create_lab("cursor", 2, 0)
    assert lab_tool.run_hook(lab, "stop", '{"conversation_id": "c", "status": "aborted", "loop_count": 0}') == "{}"


def test_a_prompt_the_person_typed_is_not_counted_as_continuing():
    lab = lab_tool.create_lab("claude-code", 1, 0)
    lab_tool.run_hook(lab, "stop", '{"session_id": "s"}')
    lab_tool.run_hook(lab, "prompt", '{"session_id": "s", "prompt": "are you there?"}')
    lab_tool.run_hook(lab, "stop", '{"session_id": "s", "last_assistant_message": "yes"}')
    summary = lab_tool.summarize(lab_tool.load_lab(lab), lab_tool.read_log(lab))
    assert (summary["asked"], summary["continued"]) == (1, 0)


def test_a_continuation_that_arrives_as_a_prompt_event_counts():
    lab = lab_tool.create_lab("gemini-cli", 1, 0)
    text = json.loads(lab_tool.run_hook(lab, "stop", '{"session_id": "s"}'))["reason"]
    lab_tool.run_hook(lab, "prompt", json.dumps({"session_id": "s", "prompt": text}))
    lab_tool.run_hook(lab, "stop", '{"session_id": "s"}')
    summary = lab_tool.summarize(lab_tool.load_lab(lab), lab_tool.read_log(lab))
    assert (summary["continued"], summary["sent_as_prompt"]) == (1, 1)


@pytest.mark.parametrize("typed", [True, False])
def test_events_within_one_clock_tick_keep_their_order(typed, monkeypatch):
    """The clock on Windows can stand still for 16 ms, longer than a hook takes."""
    monkeypatch.setattr(lab_tool.time, "time", lambda: 1000.0)
    monkeypatch.setattr(lab_tool.time, "time_ns", lambda: 1000 * 10**9)
    lab = lab_tool.create_lab("gemini-cli", 1, 0)
    text = json.loads(lab_tool.run_hook(lab, "stop", '{"session_id": "s"}'))["reason"]
    lab_tool.run_hook(lab, "prompt", json.dumps({"session_id": "s", "prompt": "are you there?" if typed else text}))
    lab_tool.run_hook(lab, "stop", '{"session_id": "s"}')
    summary = lab_tool.summarize(lab_tool.load_lab(lab), lab_tool.read_log(lab))
    ours = 0 if typed else 1
    assert (summary["stops"], summary["asked"], summary["continued"], summary["sent_as_prompt"]) == (2, 1, ours, ours)


def test_email_and_environment_values_stay_out_of_the_log(monkeypatch):
    lab = lab_tool.create_lab("cursor", 0, 0)
    monkeypatch.setenv("CURSOR_USER_EMAIL", "me@example.com")
    lab_tool.run_hook(lab, "stop", '{"conversation_id": "c", "user_email": "me@example.com"}')
    text = (lab / "log.jsonl").read_text(encoding="utf-8")
    assert "me@example.com" not in text and "CURSOR_USER_EMAIL" in text


@pytest.mark.parametrize("payload", ["", "not json", "[1]", "null", '{"session_id": 5}'])
def test_the_hook_never_fails_the_agent(payload, capsys, monkeypatch, tmp_path):
    lab = lab_tool.create_lab("codex", 0, 0)
    for folder in (lab, tmp_path):  # the second one is no lab at all
        run = subprocess.run(
            [sys.executable, str(SCRIPT), "hook", "--lab", str(folder), "--event", "stop"],
            input=payload,
            text=True,
            capture_output=True,
            timeout=60,
        )
        assert (run.returncode, run.stdout.strip()) == (0, "{}")
    assert not (tmp_path / "log.jsonl").exists()


def test_writes_only_inside_its_own_temporary_folder(tmp_path, temp_root):
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(temp_root),
        "TEMP": str(temp_root),
        "TMP": str(temp_root),
        "GIT_DIR": str(cwd / "someone-elses.git"),
    }
    for agent in lab_tool.AGENTS:
        for action in ("setup", "dry-run"):
            subprocess.run(
                [sys.executable, str(SCRIPT), action, agent, "--times", "1"],
                env=env,
                cwd=cwd,
                check=True,
                capture_output=True,
                timeout=60,
            )
    assert list(home.iterdir()) == list(cwd.iterdir()) == []
    labs = list(temp_root.iterdir())
    assert len(labs) == 8 and all(p.name.startswith(lab_tool.PREFIX) for p in labs)


def test_setup_prints_the_command_to_run(capsys):
    assert lab_tool.main(["setup", "claude-code", "--cap", "20"]) == 0
    out = capsys.readouterr().out
    assert "CLAUDE_CODE_STOP_HOOK_BLOCK_CAP=20 claude " in out and "report" in out


@pytest.mark.parametrize(
    "argv",
    [
        ["setup", "codex", "--cap", "3"],
        ["setup", "gemini-cli", "--interrupt-hook"],
        ["setup", "codex", "--claude-style"],
        ["setup", "codex", "--times", "-1"],
        ["report", "."],
    ],
)
def test_options_an_agent_does_not_have_are_refused(argv, capsys):
    assert lab_tool.main(argv) == 2
    assert capsys.readouterr().err.startswith("stop_hook_lab: ")


def test_report_before_anything_ran_says_so():
    lab = lab_tool.create_lab("codex", 1, 0)
    text = lab_tool.format_report(lab_tool.summarize(lab_tool.load_lab(lab), []))
    assert "never ran" in text and "trust" in text
