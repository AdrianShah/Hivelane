"""The last step of `up` and `join`, once the room is settled: start the daemon,
register the repo with it, wait to see it connected, and print the summary with
the line to share.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from hivelane.cli_common import CommandFailed, ConfigError, mark, say, service_errors
from hivelane.links import INSTALL_COMMAND, agent_join_prompt, room_url, share_link
from hivelane.status_cli import find_repo_entry, is_single_room, peers_text

if TYPE_CHECKING:
    from hivelane.config import HivelaneConfig

# How long `hivelane up` waits for the repo to report connected (or fatal).
CONNECT_WAIT = 5.0
POLL_INTERVAL = 0.2
# Foreground mode: how long to wait for the in-process daemon to answer.
FOREGROUND_ATTACH_WAIT = 15.0


def connect_and_finish(
    args: argparse.Namespace,
    root: Path,
    port: int,
    config: HivelaneConfig,
    name: str,
    name_source: str,
    svc: Any,
    *,
    via_repo_lookup: bool = False,
    created_room: bool = False,
) -> int:
    # 3. the daemon
    if args.foreground:
        print_summary(config, name_source)
        return run_foreground(svc, port, root, config, via_repo_lookup=via_repo_lookup)

    if is_single_room(svc.status(port)):
        raise CommandFailed(
            f"port {port} is held by a single-room `hivelane join` daemon, which would "
            "shadow this repo; stop it (Ctrl+C in its terminal) and run `hivelane up` again"
        )
    with service_errors(svc, "could not start the background daemon"):
        pid = svc.start_background(port)
    say(f"  {mark('ok')} daemon running on port {port} (pid {pid})")
    with service_errors(svc, f"could not connect {root} to the daemon"):
        svc.connect_repo(port, root, config, via_repo_lookup=via_repo_lookup)
    entry = wait_for_repo(svc, port, root)
    ok = report_connection(entry, name, str(svc.log_path()))
    if not ok:
        return 1
    # 4. the desktop bee: one line, started detached (never holds this command open).
    if args.bee:
        from hivelane import bee

        shown = bee.start(port)
        on = shown.startswith("on")
        say(f"  {mark('ok' if on else 'info')} desktop bee {shown}" + ("  (`hivelane bee off` hides it)" if on else ""))
    # The relay answered for this room just now: it made it, or it knows us in it.
    room_exists = created_room or (
        entry is not None and bool(entry.get("connected") or entry.get("awaiting_approval"))
    )
    print_summary(config, name_source, share=room_exists)
    return 0


def wait_for_repo(svc: Any, port: int, root: Path, timeout: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Poll the daemon until this repo reports connected, fatal or held for
    an owner's approval, or time runs out. Returns the last entry seen (None
    if it never appeared).

    A held join returns at once: `hivelane up` is often run by an agent in a
    tool call, and an owner may take minutes (or be away), so the command must
    not sit there. The daemon finishes the join in the background, asking the
    owner again if the relay's hold times out (daemon.APPROVAL_*)."""
    import time

    deadline = time.monotonic() + (CONNECT_WAIT if timeout is None else timeout)
    entry: Optional[dict[str, Any]] = None
    while True:
        found = find_repo_entry(svc.status(port), root)
        if found is not None:
            entry = found
            if entry.get("connected") or entry.get("fatal") or entry.get("awaiting_approval"):
                return entry
        if time.monotonic() >= deadline:
            return entry
        time.sleep(POLL_INTERVAL)


def report_connection(entry: Optional[dict[str, Any]], name: str, log_hint: str) -> bool:
    """Print how the repo's relay connection looks. False means fatal."""
    if entry is None:
        say(f"  {mark('info')} the daemon has not reported this repo yet")
        say(f"      check `hivelane status`; logs: {log_hint}")
        return True
    if entry.get("fatal"):
        say(f"  {mark('fail')} the relay refused this repo: {entry['fatal']}")
        say(f"      logs: {log_hint}")
        return False
    if entry.get("connected"):
        say(f"  {mark('ok')} connected as {entry.get('name') or name} ({peers_text(entry.get('peers'))})")
        return True
    if entry.get("awaiting_approval"):
        say(f"  {mark('info')} waiting for the owner of room {entry.get('room')} to let you in")
        say(
            "      you can keep working: the daemon joins in the background as soon as they do,\n"
            "      and the desktop bee or `hivelane status` shows when you are in"
        )
        return True
    say(f"  {mark('info')} still connecting to the relay; the daemon keeps retrying in the background")
    say("      check progress with `hivelane status`")
    return True


def run_foreground(
    svc: Any, port: int, root: Path, config: HivelaneConfig, *, via_repo_lookup: bool = False
) -> int:
    """Serve in this process; register the repo from a helper thread once the
    daemon answers, since serve() only returns on shutdown."""
    import threading
    import time

    if svc.is_running(port):
        raise ConfigError(
            f"a Hivelane daemon is already running on port {port}; stop it with "
            "`hivelane down`, or drop --foreground"
        )

    def attach() -> None:
        deadline = time.monotonic() + FOREGROUND_ATTACH_WAIT
        while not svc.is_running(port):
            if time.monotonic() >= deadline:
                say(f"hivelane: the daemon did not come up on port {port}", err=True)
                return
            time.sleep(POLL_INTERVAL)
        try:
            svc.connect_repo(port, root, config, via_repo_lookup=via_repo_lookup)
        except Exception as exc:  # reported, never fatal to the serving thread
            say(f"hivelane: could not connect {root}: {exc}", err=True)
            return
        report_connection(wait_for_repo(svc, port, root), config.name or "", str(svc.log_path()))

    say()
    say(f"hivelane: running the daemon in the foreground on port {port} (Ctrl+C to stop)")
    threading.Thread(target=attach, name="hivelane-attach", daemon=True).start()
    try:
        with service_errors(svc, "the daemon failed"):
            return int(svc.serve(port) or 0)
    except KeyboardInterrupt:
        say("\nhivelane: stopped")
        return 0


def print_summary(config: HivelaneConfig, name_source: str, *, share: bool = True) -> None:
    """What this repo is connected to and, with share, the invite to send. An
    invite is only worth printing for a room the relay is known to have."""
    from hivelane.config import DEFAULT_RELAY

    room = config.room or ""
    say()
    say(f"  room       {room}")
    say(f"  relay      {config.relay}" + ("" if config.relay != DEFAULT_RELAY else " (default)"))
    say(f"  name       {config.name}  (from {name_source})")
    say(f"  dashboard  {room_url(config.relay, room)}")
    if config.e2e:
        say("  e2e        on: paths, diffs and prompts are encrypted; the relay sees hashes")
    say()
    if not share:
        say(f"No invite link yet: the relay has not confirmed that room {room} still exists.")
        say("Run `hivelane up` again in a minute to get one.")
        return
    from hivelane.config import transport_problem

    invite = config.invite_secret(room)
    insecure_relay = bool(transport_problem(config.relay, False))
    if invite:
        say("Share with teammates (the line to share; it lets them in, anyone with just the code waits for you):")
        say(f"  {share_link(config.relay, room, invite)}")
    else:
        say("Share with teammates (they will wait for your approval; `hivelane invite` prints a link that skips it):")
        say(f"  {share_command(room, config.relay)}")
    say("  or have them paste this into their coding agent, any agent:")
    say(f"  {agent_join_prompt(config.relay, room, insecure=insecure_relay, invite=invite)}")
    if config.e2e:
        say(f"  and, separately (not in the same message), the room key: `hivelane key show {room}`")


def share_command(room: str, relay: str) -> str:
    """What a teammate runs to join. Never carries an e2e room key: that goes
    to them separately (`hivelane key set ROOM`), so a leaked share line alone
    reads nothing."""
    import shlex

    from hivelane.config import DEFAULT_RELAY, transport_problem

    command = f"{INSTALL_COMMAND} && hivelane up --room {shlex.quote(room)}"
    if relay != DEFAULT_RELAY:
        command += f" --relay {shlex.quote(relay)}"
        if transport_problem(relay, False):
            command += " --insecure"
    return command
