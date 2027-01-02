"""Measure the wall time of one `hivelane hook claude-code` invocation.

Claude Code spawns the hook as a fresh process before and after every edit, so
its cold start is paid on every file write the agent makes. This runs the hook
N times as a subprocess with a representative PreToolUse payload against

  (a) no daemon listening (connection refused, the fail-open path), and
  (b) a stub HTTP server that answers every event with an allow ack,
  (c) the real daemon (token auth, no room), and with --relay
  (d) the real daemon connected to a real relay (edit_check round trip),

and prints p50/p95 wall time for each, next to the cost of starting a bare
interpreter, which no hook can beat.

Usage:
    .venv/Scripts/python scripts/bench_hook.py            # 20 runs per scenario
    .venv/Scripts/python scripts/bench_hook.py -n 50
    .venv/Scripts/python scripts/bench_hook.py --agent codex
    .venv/Scripts/python scripts/bench_hook.py --command "hivelane hook claude-code"
    .venv/Scripts/python scripts/bench_hook.py --shell --relay          # a Bash PreToolUse
    .venv/Scripts/python scripts/bench_hook.py --shell --relay --repo .  # ... snapshotting this repo

--stop times the end of a turn (the hook autopilot adds), answered with nothing
to do: what a person who has it installed pays per turn while it has no work.

--shell times a shell command's PreToolUse instead of an edit: the hook
parses the command (hivelane/shell_parse.py), and with --relay the daemon
edit-checks its target and takes the git snapshot (hivelane/shell_watch.py)
before answering. The work directory is a fresh git repo; --repo points the
daemon and the command at an existing one instead (nothing in it is written).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

ALLOW_ACK = json.dumps({"decision": "allow", "reason": "", "file_path": None, "others": []}).encode()


class AllowHandler(BaseHTTPRequestHandler):
    """Answers POST /events with an allow ack, like an idle daemon would."""

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(ALLOW_ACK)))
        self.end_headers()
        self.wfile.write(ALLOW_ACK)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def default_command(agent: str = "claude-code") -> list[str]:
    """The console script Claude Code actually runs, falling back to -m.

    The installed entry point imports hivelane.cli the same way the hook does in
    production, so it is the honest thing to time.
    """
    scripts = Path(sys.executable).parent
    for name in ("hivelane.exe", "hivelane"):
        candidate = scripts / name
        if candidate.exists():
            return [str(candidate), "hook", agent]
    found = shutil.which("hivelane")
    if found:
        return [found, "hook", agent]
    return [sys.executable, "-m", "hivelane.cli", "hook", agent]


def shell_payload(target: Path, agent: str = "claude-code") -> bytes:
    """A shell command that writes `target`: a pre_shell with one target."""
    command = f"sed -i 's/pass/return 1/' {target.name} && npm run build > build.log"
    tool = {"codex": "Bash", "gemini-cli": "run_shell_command", "cursor": "Shell"}.get(agent, "Bash")
    event = {"cursor": "preToolUse", "gemini-cli": "BeforeTool"}.get(agent, "PreToolUse")
    return json.dumps(
        {
            "session_id": "bench",
            "conversation_id": "bench",
            "cwd": str(target.parent),
            "hook_event_name": event,
            "tool_name": tool,
            "tool_use_id": "toolu_bench",
            "tool_input": {"command": command, "description": "bench"},
        }
    ).encode()


def stop_payload(target: Path) -> bytes:
    """The end of a turn; Claude Code and Codex share the fields."""
    return json.dumps(
        {
            "session_id": "bench",
            "cwd": str(target.parent),
            "permission_mode": "default",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "last_assistant_message": "Done.",
        }
    ).encode()


def payload(target: Path, agent: str = "claude-code") -> bytes:
    if agent == "codex":
        return json.dumps(
            {
                "session_id": "bench",
                "turn_id": "t1",
                "cwd": str(target.parent),
                "hook_event_name": "PreToolUse",
                "model": "gpt-5-codex",
                "permission_mode": "default",
                "tool_name": "apply_patch",
                "tool_use_id": "call_bench",
                "tool_input": {
                    "command": "\n".join(
                        [
                            "*** Begin Patch",
                            f"*** Update File: {target.name}",
                            "@@",
                            "-def room():",
                            "+def room(code: str):",
                            "*** End Patch",
                            "",
                        ]
                    )
                },
            }
        ).encode()
    return json.dumps(
        {
            "session_id": "bench",
            "transcript_path": str(target.parent / "transcript.jsonl"),
            "cwd": str(target.parent),
            "permission_mode": "default",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_use_id": "toolu_bench",
            "tool_input": {
                "file_path": str(target),
                "old_string": "def room():",
                "new_string": "def room(code: str):",
            },
        }
    ).encode()


def time_runs(command: list[str], stdin: bytes, env: dict[str, str], runs: int, warmup: int) -> list[float]:
    samples: list[float] = []
    for i in range(warmup + runs):
        start = time.perf_counter()
        result = subprocess.run(command, input=stdin, env=env, capture_output=True)
        elapsed = (time.perf_counter() - start) * 1000.0
        if result.returncode != 0:
            raise SystemExit(f"hook exited {result.returncode}: {result.stderr.decode(errors='replace')}")
        if i >= warmup:
            samples.append(elapsed)
    return samples


def percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    # Nearest-rank on the sorted list; good enough for a 20-sample latency check.
    rank = max(0, min(len(ordered) - 1, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[rank]


def report(label: str, samples: list[float]) -> None:
    print(
        f"{label:<28} n={len(samples):<3} "
        f"p50={percentile(samples, 50):7.1f} ms  "
        f"p95={percentile(samples, 95):7.1f} ms  "
        f"min={min(samples):7.1f} ms  "
        f"mean={statistics.fmean(samples):7.1f} ms"
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-n", "--runs", type=int, default=20, help="timed runs per scenario (default 20)")
    parser.add_argument("--warmup", type=int, default=2, help="untimed runs first, to settle disk caches")
    parser.add_argument("--agent", default="claude-code", help="adapter to bench: claude-code or codex")
    parser.add_argument("--command", default=None, help="hook command line (default: the installed hivelane script)")
    parser.add_argument("--relay", action="store_true", help="also time the full hook -> daemon -> relay round trip")
    parser.add_argument("--shell", action="store_true", help="time a shell command's PreToolUse instead of an edit")
    parser.add_argument("--stop", action="store_true", help="time the end-of-turn hook instead of an edit")
    parser.add_argument("--repo", default=None, help="with --shell --relay: snapshot this existing git repo")
    args = parser.parse_args(argv)

    command = shlex.split(args.command, posix=os.name != "nt") if args.command else default_command(args.agent)
    print(f"command: {' '.join(command)}")

    with tempfile.TemporaryDirectory(prefix="hivelane-bench-") as work:
        work_path = Path(work)
        target = work_path / "room.py"
        target.write_text("def room():\n    pass\n" * 50, encoding="utf-8")
        root = work_path
        if args.shell:
            if args.repo:
                root = Path(args.repo).resolve()
                target = root / "room.py"
            else:
                subprocess.run(["git", "init", "-q", str(work_path)], check=True)
            stdin = shell_payload(target, args.agent)
        elif args.stop:
            stdin = stop_payload(target)
        else:
            stdin = payload(target, args.agent)

        env = dict(os.environ)
        # Keep the offline notice's rate-limit state out of the user's real home.
        env["HIVELANE_HOME"] = str(work_path / "home")

        # What no hook can beat on this machine: starting the interpreter at all.
        report("floor (python -c pass)", time_runs([sys.executable, "-c", "pass"], b"", env, args.runs, args.warmup))

        env["HIVELANE_PORT"] = str(unused_port())
        report("no daemon (refused)", time_runs(command, stdin, env, args.runs, args.warmup))

        server = ThreadingHTTPServer(("127.0.0.1", 0), AllowHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env["HIVELANE_PORT"] = str(server.server_address[1])
            report("stub daemon (allow ack)", time_runs(command, stdin, env, args.runs, args.warmup))
        finally:
            server.shutdown()
            server.server_close()

        # The real daemon: token file read by the hook, Host + token checked
        # by the daemon's guard, event routed (to no repo: an allow ack).
        os.environ["HIVELANE_HOME"] = env["HIVELANE_HOME"]
        report("real daemon (token auth)", time_real_daemon(command, stdin, env, args.runs, args.warmup))

        # The whole path: hook -> daemon (symbol extraction) -> relay
        # edit_check round trip -> ack, against a relay on a free port.
        if args.relay:
            label = "daemon + relay (shell+snap)" if args.shell else "daemon + relay (edit_check)"
            report(label, time_relay_round_trip(command, stdin, env, root, args.runs, args.warmup))
    return 0


def time_relay_round_trip(
    command: list[str], stdin: bytes, env: dict[str, str], work: Path, runs: int, warmup: int
) -> list[float]:
    import asyncio
    import contextlib
    import io
    import urllib.request

    from hivelane.daemon import Daemon

    relay_port = unused_port()
    relay_env = dict(env, HIVELANE_ENV="development", ROOM_CREATE_LIMIT="0", WS_ATTEMPT_LIMIT="0")
    relay = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "server.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(relay_port),
            "--log-level",
            "warning",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=relay_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{relay_port}/health", timeout=1).read()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise SystemExit("the relay did not come up")
                time.sleep(0.1)
        request = urllib.request.Request(f"http://127.0.0.1:{relay_port}/rooms", data=b"", method="POST")
        created = json.loads(urllib.request.urlopen(request, timeout=5).read())
        room = created["room_id"]
        port = unused_port()
        # The room's owner token: a join without it waits for an owner's approval.
        daemon = Daemon(
            room,
            "bench",
            server=f"ws://127.0.0.1:{relay_port}/ws",
            port=port,
            root=str(work),
            owner_token=created.get("owner_token"),
        )
        daemon.ensure_token()

        def serve() -> None:
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(daemon.run())

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not daemon._default.connection.connected:
            if time.monotonic() > deadline:
                raise SystemExit("the daemon did not reach the relay")
            time.sleep(0.05)
        try:
            return time_runs(command, stdin, dict(env, HIVELANE_PORT=str(port)), runs, warmup)
        finally:
            daemon.stop()
            thread.join(10)
    finally:
        relay.kill()
        relay.wait()


def time_real_daemon(command: list[str], stdin: bytes, env: dict[str, str], runs: int, warmup: int) -> list[float]:
    import asyncio
    import contextlib
    import io

    from hivelane.daemon import Daemon

    port = unused_port()
    daemon = Daemon(port=port)
    daemon.ensure_token()
    quiet = io.StringIO()

    def serve() -> None:
        with contextlib.redirect_stdout(quiet):
            asyncio.run(daemon.run())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            if time.monotonic() > deadline:
                raise SystemExit("the daemon did not come up")
            time.sleep(0.05)
    try:
        env = dict(env, HIVELANE_PORT=str(port))
        return time_runs(command, stdin, env, runs, warmup)
    finally:
        daemon.stop()
        thread.join(10)


if __name__ == "__main__":
    raise SystemExit(main())
