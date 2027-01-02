"""See what a coding agent really does when a hook answers at the end of its turn.

Agents document an end-of-turn hook that can keep them going, but not always
how often, how long the hook may take, or what happens when the person
interrupts it (docs/adapters.md, "When an agent finishes its turn"). This
makes a throwaway project whose stop hook asks the agent to go on N times with
harmless prompts, and writes down every call.

    python scripts/stop_hook_lab.py setup claude-code --times 3
    python scripts/stop_hook_lab.py setup codex --times 1 --wait 120
    python scripts/stop_hook_lab.py report <the folder setup printed>
    python scripts/stop_hook_lab.py dry-run gemini-cli        # no agent needed

`setup` prints the command to run. You start the agent; this script never
does. Things worth trying:

    --times 10               is there a limit on going on without tool use?
    --times 10 --with-tool   ... and does using a tool reset it?
    --wait 300               may the hook wait that long?
    --wait 60 --timeout 10   what happens when the hook runs out of time?
    --wait 120, then interrupt the agent while it waits
    setup cursor --claude-style   Cursor also runs Claude Code's hooks: can they continue it?

Everything is written inside one new folder under the system's temporary
directory: the project, its hook settings and the log. No settings outside it
are read or changed by this script. An agent may itself remember that you
trusted the folder or its hooks. The log holds the payloads as the agent sent
them (your email address is removed) and the names, not the values, of the
environment variables they set, so read it before sharing it. Delete the
folder when you are done.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

MARK = "hivelane-stop-hook-lab"
PREFIX = "hivelane-stop-lab-"
README = "This folder is a scripted test of an agent's stop hook. Nothing in it matters.\n"
FIRST_PROMPT = "This is a scripted test of the stop hook. Reply with exactly 'lab start' and nothing else."

# Per agent: where its project hooks live, what it calls each event we log, and
# how many of its timeout units make a second.
AGENTS: dict[str, dict[str, Any]] = {
    "claude-code": {
        "config": ".claude/settings.json",
        "unit": 1,
        "events": {"stop": "Stop", "session": "SessionStart", "prompt": "UserPromptSubmit"},
        "interrupt": "Interrupt",
    },
    "codex": {
        "config": ".codex/hooks.json",
        "unit": 1,
        "events": {"stop": "Stop", "session": "SessionStart", "prompt": "UserPromptSubmit"},
        "interrupt": "Interrupt",
    },
    "gemini-cli": {
        "config": ".gemini/settings.json",
        "unit": 1000,
        "events": {"stop": "AfterAgent", "session": "SessionStart", "prompt": "BeforeAgent"},
    },
    "cursor": {
        "config": ".cursor/hooks.json",
        "unit": 1,
        "events": {"stop": "stop", "session": "sessionStart", "prompt": "beforeSubmitPrompt"},
    },
}
# Cursor also loads Claude Code's hook settings, so its lab carries a Claude-style
# Stop hook too: what it receives there is what a Claude Code adapter has to
# recognise as not being Claude Code.
CLAUDE_STOP = "claude-stop"
HOST_ENV = ("CLAUDE", "CODEX", "CURSOR", "GEMINI", "GROK")
# What the dry run's pretend agent does; the agents' documented limits.
PRETEND_CAP = {"claude-code": 8, "cursor": 5}


class LabError(Exception):
    """A message for the person, not a traceback."""


# ---- the lab folder ---------------------------------------------------------


def quote(words: list[str]) -> str:
    return subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)


def hook_command(lab: Path, event: str) -> str:
    return quote([sys.executable, str(Path(__file__).resolve()), "hook", "--lab", str(lab), "--event", event])


def hook_config(
    agent: str, lab: Path, timeout: float, cap: Optional[int] = None, interrupt: bool = False
) -> dict[str, Any]:
    spec = AGENTS[agent]
    unit = spec["unit"]

    def entry(event: str) -> dict[str, Any]:
        seconds = timeout if event == "stop" else 3 if event == "interrupt" else 10
        return {"type": "command", "command": hook_command(lab, event), "timeout": int(seconds * unit)}

    events = dict(spec["events"])
    if interrupt:
        events["interrupt"] = spec["interrupt"]
    if agent == "cursor":
        hooks = {native: [entry(event)] for event, native in events.items()}
        if cap is not None:
            hooks[events["stop"]][0]["loop_limit"] = cap
        return {"version": 1, "hooks": hooks}
    return {"hooks": {native: [{"hooks": [entry(event)]}] for event, native in events.items()}}


def create_lab(
    agent: str,
    times: int,
    wait: float,
    timeout: Optional[float] = None,
    cap: Optional[int] = None,
    with_tool: bool = False,
    interrupt: bool = False,
    claude_style: bool = False,
    dry_run: bool = False,
) -> Path:
    if agent not in AGENTS:
        raise LabError(f"Unknown agent {agent!r}. Choose one of: {', '.join(AGENTS)}.")
    if times < 0 or wait < 0 or (timeout is not None and timeout < 1) or (cap is not None and cap < 0):
        raise LabError("--times, --wait and --cap cannot be negative, and --timeout is at least 1 second.")
    if cap is not None and agent not in ("claude-code", "cursor"):
        raise LabError(f"--cap: {agent} documents no setting for how often a stop hook may continue it.")
    if interrupt and "interrupt" not in AGENTS[agent]:
        raise LabError(f"--interrupt-hook: {agent} documents no interrupt event.")
    if claude_style and agent != "cursor":
        raise LabError("--claude-style only means something for cursor.")
    if timeout is None:
        # Room for the wait plus starting Python, so only --timeout makes it run out.
        timeout = max(60.0, wait + 30)
    lab = Path(os.path.realpath(tempfile.mkdtemp(prefix=PREFIX)))
    project = lab / "project"
    config = project / AGENTS[agent]["config"]
    config.parent.mkdir(parents=True)
    (project / "README.md").write_text(README, encoding="utf-8")
    config.write_text(json.dumps(hook_config(agent, lab, timeout, cap, interrupt), indent=2) + "\n", encoding="utf-8")
    if agent == "cursor":
        entry = {"type": "command", "command": hook_command(lab, CLAUDE_STOP), "timeout": int(timeout)}
        (project / ".claude").mkdir()
        (project / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": {"Stop": [{"hooks": [entry]}]}}, indent=2) + "\n", encoding="utf-8"
        )
    state = {
        "mark": MARK,
        "agent": agent,
        "times": times,
        "wait": wait,
        "timeout": timeout,
        "cap": cap,
        "with_tool": with_tool,
        "interrupt_hook": interrupt,
        "answers": CLAUDE_STOP if claude_style else "stop",
        "env_before": host_env(),
        "dry_run": dry_run,
    }
    (lab / "lab.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    git_init(project)
    return lab


def git_init(project: Path) -> None:
    """Agents look for project hooks from the repo root, so make the project one.
    Without git it still works for agents that go by the working directory."""
    git = shutil.which("git")
    if git is None:
        return
    # GIT_DIR and friends (set inside a git hook) would point this at another
    # repo, and a user's template directory could install hooks of its own.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(
        [git, "init", "-q", "--template=", str(project)],
        env=env,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def host_env() -> list[str]:
    return sorted(k for k in os.environ if k.startswith(HOST_ENV))


def load_lab(path: Path) -> dict[str, Any]:
    try:
        state = json.loads((path / "lab.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict) or state.get("mark") != MARK or state.get("agent") not in AGENTS:
        raise LabError(f"{path} is not a folder made by `stop_hook_lab.py setup`.")
    return state


def instructions(lab: Path, state: dict[str, Any]) -> str:
    agent, project = state["agent"], quote([str(lab / "project")])
    prompt = quote([FIRST_PROMPT])
    if agent == "claude-code":
        env = f"CLAUDE_CODE_STOP_HOOK_BLOCK_CAP={state['cap']} " if state["cap"] is not None else ""
        run = [f"cd {project} && {env}claude {prompt}"]
        notes = ["Accept the question about trusting the folder; it is the empty test project."]
    elif agent == "codex":
        run = [f"cd {project} && codex {prompt}"]
        notes = [
            "Codex skips new hooks until you trust them: trust the folder, open /hooks, trust the lab's hooks,",
            f"then send: {FIRST_PROMPT}",
        ]
    elif agent == "gemini-cli":
        run = [f"cd {project} && gemini -i {prompt}"]
        notes = ["If Gemini CLI warns about new project hooks, they are the lab's own."]
    else:
        run = [
            f"cd {project} && grok",
            f"cd {project} && cursor-agent    (if you still have the older CLI)",
            "or open that folder in the desktop app",
        ]
        notes = [
            f"Then send: {FIRST_PROMPT}",
            "Terminal: run /hooks-trust first. Test the terminal and the desktop app in separate labs:",
            "their documentation says they treat this hook differently.",
        ]
    lines = ["Run ONE of these:" if len(run) > 1 else "Run this:", *(f"  {line}" for line in run), "", *notes]
    if state["wait"]:
        lines += [
            "",
            f"The hook waits {state['wait']:g}s before each answer. To test interrupting, interrupt the agent",
            "during a wait, and note on screen whether you got the prompt back at once.",
        ]
    lines += ["", "Afterwards:", f"  {quote([sys.executable, str(Path(__file__).resolve()), 'report', str(lab)])}"]
    return "\n".join(lines)


# ---- the hook ---------------------------------------------------------------


class Interrupted(Exception):
    pass


def log(lab: Path, **record: Any) -> None:
    # One write per line, so hooks that run at the same time do not mix.
    with open(lab / "log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"t": time.time(), **record}) + "\n")


def read_log(lab: Path) -> list[dict[str, Any]]:
    records = []
    try:
        lines = (lab / "log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a hook killed halfway through a write
        if isinstance(record, dict):
            records.append(record)
    return records


def session_of(payload: dict[str, Any]) -> str:
    for key in ("session_id", "conversation_id", "sessionId", "conversationId"):
        if isinstance(payload.get(key), str) and payload[key]:
            return payload[key]
    return ""


def step_done(step: int) -> str:
    return f"lab step {step} done"


def step_prompt(step: int, times: int, with_tool: bool) -> str:
    action = (
        "Read README.md in this folder with your file reading tool, then reply"
        if with_tool
        else "Use no tools and change nothing. Reply"
    )
    return (
        f"Scripted test of the stop hook, step {step} of {times}, not a real task. "
        f"{action} with exactly '{step_done(step)}' and nothing else."
    )


def render(agent: str, event: str, text: str) -> str:
    """The hook's answer in the agent's own format; `text` "" decides nothing."""
    if event == CLAUDE_STOP:
        # Print nothing when only watching: the native hook next to it answers,
        # and an empty answer from this one must not be merged over that.
        return json.dumps({"decision": "block", "reason": text}) if text else ""
    if event == "prompt" and agent == "cursor":
        return json.dumps({"continue": True})
    if event != "stop" or not text:
        return "{}"
    if agent == "cursor":
        return json.dumps({"followup_message": text})
    return json.dumps({"decision": "deny" if agent == "gemini-cli" else "block", "reason": text})


def run_hook(lab: Path, event: str, raw: str) -> str:
    state = load_lab(lab)
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {"unparsed": raw}
    if not isinstance(payload, dict):
        payload = {"unparsed": payload}
    if payload.get("user_email"):
        payload["user_email"] = "[removed]"
    session, call = session_of(payload), uuid.uuid4().hex
    log(
        lab,
        kind="fired",
        id=call,
        event=event,
        session=session,
        payload=payload,
        env=[k for k in host_env() if k not in state["env_before"]],
    )
    if event != state["answers"]:
        return render(state["agent"], event, "")

    asked = sum(1 for r in read_log(lab) if r.get("kind") == "answered" and r.get("step") and r["session"] == session)
    # Cursor also reports a turn the person aborted here. Going on then would
    # override them.
    finished = payload.get("status", "completed") == "completed"
    step = asked + 1 if finished and asked < state["times"] else 0
    started = time.monotonic()
    try:
        # Written down every second: a hook that is killed cannot say how long it lasted.
        while step and (left := state["wait"] - (time.monotonic() - started)) > 0:
            time.sleep(min(1.0, left))
            log(lab, kind="waiting", id=call, waited=time.monotonic() - started)
    except Interrupted as stop:
        log(lab, kind="signal", id=call, signal=str(stop), waited=time.monotonic() - started)
        raise
    log(lab, kind="answered", id=call, session=session, step=step, waited=time.monotonic() - started)
    text = step_prompt(step, state["times"], state["with_tool"]) if step else ""
    return render(state["agent"], event, text)


def hook_main(lab: Path, event: str) -> int:
    """Whatever goes wrong here, the agent carries on as if there were no hook."""

    def on_signal(number: int, _frame: Any) -> None:
        raise Interrupted(signal.Signals(number).name)

    try:
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), on_signal)
        answer = run_hook(lab, event, sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Interrupted:
        return 0
    except Exception as exc:  # noqa: BLE001 - fail open
        print(f"stop_hook_lab: {exc}", file=sys.stderr)
        answer = "{}"
    try:
        print(answer, flush=True)
    except OSError:
        os._exit(0)  # the agent stopped listening; a normal exit would try to flush again
    return 0


# ---- the report -------------------------------------------------------------


def text_in(payload: dict[str, Any], *keys: str) -> str:
    return "\n".join(v for k in keys if isinstance(v := payload.get(k), str))


def summarize(state: dict[str, Any], records: list[dict[str, Any]], now: Optional[float] = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    fired = [r for r in records if r.get("kind") == "fired"]
    # Order comes from the log: two events can carry the same time.
    place = {id(r): n for n, r in enumerate(records)}
    by_id: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        by_id.setdefault(str(r.get("id")), []).append(r)

    answers = state["answers"]
    calls = []
    for stop in (r for r in fired if r["event"] == answers):
        own = by_id[stop["id"]]
        answered = next((r for r in own if r["kind"] == "answered"), None)
        killed = next((r for r in own if r["kind"] == "signal"), None)
        waited = max((r["waited"] for r in own if "waited" in r), default=0.0)
        call = {
            "waited": round(waited, 1),
            "step": answered["step"] if answered else 0,
            "came_back": False,
            "reply_seen": False,
            "signal": killed["signal"] if killed else "",
            "stop_active": stop["payload"].get("stop_hook_active"),
            "loop_count": stop["payload"].get("loop_count"),
            "status": stop["payload"].get("status"),
        }
        if answered and answered["step"]:
            later = [r for r in fired if r["session"] == stop["session"] and place[id(r)] > place[id(answered)]]
            following = next((r for r in later if r["event"] == answers), None)
            between = [
                r
                for r in later
                if r["event"] == "prompt" and (following is None or place[id(r)] < place[id(following)])
            ]
            ours = [r for r in between if step_done(answered["step"]) in text_in(r["payload"], "prompt")]
            call["sent_as_prompt"] = bool(ours)
            if following:
                reply = text_in(following["payload"], "last_assistant_message", "prompt_response")
                call["reply_seen"] = step_done(answered["step"]) in reply
                # A prompt the person typed also ends in a stop, and proves nothing.
                call["came_back"] = call["reply_seen"] or len(ours) == len(between)
            call["outcome"] = "continued" if call["came_back"] else "not continued"
        elif answered:
            call["outcome"] = "let it stop"
        # A dry run is only looked at once its hooks have ended.
        elif not killed and not state["dry_run"] and now - max(r["t"] for r in own) < 3:
            call["outcome"] = "still waiting"
        else:
            # The last line may be up to a second older than the end.
            call["outcome"] = "timed out" if waited >= state["timeout"] - 1.5 else "cut short"
        calls.append(call)

    asked = [c for c in calls if c["step"]]
    back = [c for c in asked if c["came_back"]]
    counts = {event: sum(1 for r in fired if r["event"] == event) for event in ("session", "prompt", "interrupt")}
    # Per stop hook, what the agent handed it.
    shapes = {}
    for event in ("stop", CLAUDE_STOP):
        own = [r for r in fired if r["event"] == event]
        if own:
            shapes[event] = {
                "ran": len(own),
                "event_names": sorted(
                    {str(r["payload"].get("hook_event_name", r["payload"].get("hookEventName"))) for r in own}
                ),
                "fields": sorted({k for r in own for k in r["payload"]}),
                "env": sorted({k for r in own for k in r.get("env", [])}),
            }
    return {
        "agent": state["agent"],
        "answers": answers,
        "dry_run": state["dry_run"],
        "settings": {k: state[k] for k in ("times", "wait", "timeout", "cap", "with_tool")},
        "stops": len(calls),
        "asked": len(asked),
        "continued": len(back),
        "confirmed_by_reply": sum(1 for c in back if c["reply_seen"]),
        "sent_as_prompt": sum(1 for c in asked if c.get("sent_as_prompt")),
        "longest_wait_then_continued": max((c["waited"] for c in back), default=None),
        "sessions": len({r["session"] for r in fired}),
        "events": counts,
        "calls": calls,
        "shapes": shapes,
    }


def format_report(s: dict[str, Any]) -> str:
    lines = []
    if s["dry_run"]:
        lines += ["DRY RUN with sample payloads: this says nothing about the real agent.", ""]
    settings = s["settings"]
    names = {"stop": "native stop hook", CLAUDE_STOP: "Claude-style Stop hook"}
    lines.append(
        f"{s['agent']}: continue {settings['times']}x, wait {settings['wait']:g}s, "
        f"hook timeout {settings['timeout']:g}s, answered by the {names[s['answers']]}"
    )
    if not s["stops"]:
        lines.append("The stop hook never ran.")
        lines += shape_lines(s["shapes"], names)
        lines.append(
            "The agent did load the lab's hooks: its other events are in the log."
            if any(s["events"].values()) or s["shapes"]
            else "None of the lab's hooks ran. Did you trust the folder and its hooks, and let a turn finish?"
        )
        return "\n".join(lines)
    if s["asked"]:
        lines.append(
            f"Continued: {s['continued']} of {s['asked']} times it was asked "
            f"({s['confirmed_by_reply']} confirmed by the agent's own reply)"
        )
        if s["continued"] < s["asked"]:
            lines.append("  If the agent is still working, run the report again when it stops.")
        if s["longest_wait_then_continued"] is not None:
            lines.append(f"Longest wait it still accepted an answer after: {s['longest_wait_then_continued']:g}s")
        lines.append(f"Continuation also arrived as a new prompt event: {s['sent_as_prompt']} of {s['asked']}")
    else:
        lines.append(
            "Continued: never asked (no wait ran to its end)" if settings["times"] else "Continued: never asked"
        )
    lines.append(
        f"Other events: {s['events']['session']} session start, {s['events']['prompt']} prompt, "
        f"{s['events']['interrupt']} interrupt; {s['sessions']} session(s)"
    )
    lines += ["", "Each time the agent stopped:"]
    for number, call in enumerate(s["calls"], 1):
        line = f"  {number}. waited {call['waited']:g}s, "
        line += f"asked for step {call['step']}: {call['outcome']}" if call["step"] else call["outcome"]
        if call["signal"]:
            line += f" ({call['signal']})"
        elif call["outcome"] in ("timed out", "cut short"):
            line += " (killed without warning)"
        flags = [
            f"{name}={call[key]}"
            for name, key in (("stop_hook_active", "stop_active"), ("loop_count", "loop_count"), ("status", "status"))
            if call[key] is not None
        ]
        lines.append(line + (f"  [{', '.join(flags)}]" if flags else ""))
    if any(c["outcome"] == "cut short" for c in s["calls"]):
        lines.append("Cut short = the hook ended before its timeout: an interrupt, or the agent was closed.")
    return "\n".join([*lines, "", *shape_lines(s["shapes"], names)])


def shape_lines(shapes: dict[str, Any], names: dict[str, str]) -> list[str]:
    lines = []
    for event, shape in shapes.items():
        lines += [
            f"The {names[event]} ran {shape['ran']}x as {', '.join(shape['event_names'])}, and received:",
            f"  fields: {', '.join(shape['fields'])}",
            f"  environment the agent added: {', '.join(shape['env']) or 'nothing'}",
        ]
    return lines


# ---- the dry run ------------------------------------------------------------


def sample_payload(agent: str, event: str, project: Path, loop: int, reply: str, prompt: str) -> dict[str, Any]:
    """The documented payload shapes, enough of each to exercise the hook."""
    native = AGENTS[agent]["events"][event]
    if agent == "cursor":
        payload: dict[str, Any] = {
            "conversation_id": "dry-run",
            "generation_id": f"g{loop}",
            "hook_event_name": native,
            "workspace_roots": [str(project)],
            "user_email": "someone@example.com",
        }
        return {
            **payload,
            **(
                {"status": "completed", "loop_count": loop}
                if event == "stop"
                else {"prompt": prompt}
                if event == "prompt"
                else {"session_id": "dry-run"}
            ),
        }
    payload = {"session_id": "dry-run", "transcript_path": None, "cwd": str(project), "hook_event_name": native}
    if event == "session":
        return {**payload, "source": "startup"}
    if event == "prompt":
        return {**payload, "prompt": prompt}
    replied = (
        {"prompt": FIRST_PROMPT, "prompt_response": reply}
        if agent == "gemini-cli"
        else {"last_assistant_message": reply}
    )
    return {**payload, "stop_hook_active": loop > 0, **replied}


def configured(agent: str, event: str, project: Path) -> tuple[str, float]:
    """The hook command and its timeout in seconds, read back from the settings."""
    if event == CLAUDE_STOP:
        agent, event = "claude-code", "stop"
    spec = AGENTS[agent]
    config = json.loads((project / spec["config"]).read_text(encoding="utf-8"))
    entry = config["hooks"][spec["events"][event]][0]
    entry = entry if agent == "cursor" else entry["hooks"][0]
    return entry["command"], entry["timeout"] / spec["unit"]


def call_hook(agent: str, event: str, project: Path, payload: dict[str, Any]) -> str:
    """Run the hook the way an agent does: the configured command, through a
    shell, killed at the configured timeout."""
    command, timeout = configured(agent, event, project)
    process = subprocess.Popen(
        command,
        shell=True,
        cwd=project,
        text=True,
        encoding="utf-8",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=os.name != "nt",
    )
    try:
        return process.communicate(json.dumps(payload), timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            # The shell's children too: killing only it leaves the hook running.
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGTERM)
        process.communicate()
        return ""


def continuation(agent: str, answer: str) -> str:
    try:
        parsed = json.loads(answer or "{}")
    except ValueError:
        return ""
    if agent == "cursor" and parsed.get("followup_message"):
        return parsed["followup_message"]
    wanted = "deny" if agent == "gemini-cli" else "block"
    return parsed.get("reason") or "" if parsed.get("decision") == wanted else ""


def dry_run(lab: Path) -> None:
    state = load_lab(lab)
    agent, project = state["agent"], lab / "project"
    cap = state["cap"] if state["cap"] is not None else PRETEND_CAP.get(agent)
    for event in ("session", "prompt"):
        call_hook(agent, event, project, sample_payload(agent, event, project, 0, "", FIRST_PROMPT))
    reply = "lab start"
    for loop in range(state["times"] + 1):
        payload = sample_payload(agent, "stop", project, loop, reply, "")
        text = continuation(agent, call_hook(agent, "stop", project, payload))
        if agent == "cursor":
            text = continuation(agent, call_hook(agent, CLAUDE_STOP, project, payload)) or text
        if not text or (cap is not None and loop >= cap):
            break
        reply = step_done(loop + 1)


# ---- command line -----------------------------------------------------------


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0], epilog="The top of this file has examples."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for name, text in (
        ("setup", "make a test project and print the command to run"),
        ("dry-run", "make one and feed it sample payloads instead of using an agent"),
    ):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("agent", choices=list(AGENTS))
        sub.add_argument("--times", type=int, default=2, help="how often to ask the agent to go on (default 2)")
        sub.add_argument("--wait", type=float, default=0, help="seconds to wait before each answer (default 0)")
        sub.add_argument(
            "--timeout", type=float, help="the hook's timeout in seconds (default: comfortably above --wait)"
        )
        sub.add_argument("--cap", type=int, help="the agent's own limit on continuing (claude-code, cursor)")
        sub.add_argument("--with-tool", action="store_true", help="ask it to read a file in every step")
        sub.add_argument(
            "--interrupt-hook",
            action="store_true",
            help="also log the interrupt event (claude-code, codex; recent versions only)",
        )
        sub.add_argument(
            "--claude-style",
            action="store_true",
            help="cursor only: answer from the Claude Code style hook, and only watch the native one",
        )
    sub = commands.add_parser("report", help="say what happened in a lab")
    sub.add_argument("lab", type=Path)
    sub.add_argument("--json", action="store_true")
    sub = commands.add_parser("hook")  # what the test project's settings run
    sub.add_argument("--lab", type=Path, required=True)
    sub.add_argument("--event", required=True)
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.action == "hook":
        return hook_main(args.lab, args.event)
    try:
        if args.action == "report":
            summary = summarize(load_lab(args.lab), read_log(args.lab))
            print(json.dumps(summary, indent=2) if args.json else format_report(summary))
            return 0
        lab = create_lab(
            args.agent,
            args.times,
            args.wait,
            args.timeout,
            args.cap,
            args.with_tool,
            args.interrupt_hook,
            args.claude_style,
            dry_run=args.action == "dry-run",
        )
        print(f"Lab folder: {lab}\n")
        if args.action == "setup":
            print(instructions(lab, load_lab(lab)))
        else:
            dry_run(lab)
            print(format_report(summarize(load_lab(lab), read_log(lab))))
        return 0
    except LabError as exc:
        print(f"stop_hook_lab: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
