"""The checks behind `hivelane doctor`, from the Python version to the relay's
clock: each says what it found and, when something is wrong, how to fix it.
hivelane/doctor_cli.py prints them.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from hivelane import cli_common, relay_rooms, room_config
from hivelane.cli_common import ConfigError, project_root
from hivelane.relay_rooms import http_origin
from hivelane.status_cli import find_repo_entry, is_single_room, peers_text, repo_entries

if TYPE_CHECKING:
    from hivelane.config import HivelaneConfig

DOCTOR_HTTP_TIMEOUT = 5.0
MAX_CLOCK_SKEW = 5.0


class Check:
    def __init__(self, label: str, status: str, detail: str = "", fix: str = "") -> None:
        self.label = label
        self.status = status  # "ok" | "fail" | "skip"
        self.detail = detail
        self.fix = fix

    @property
    def failed(self) -> bool:
        return self.status == "fail"


def _relay_checks(relay: str) -> list[Check]:
    import time
    from email.utils import parsedate_to_datetime

    import httpx

    from hivelane.protocol import PROTOCOL_VERSION

    origin = http_origin(relay)
    checks: list[Check] = []
    relay_fix = "start the relay, or fix the relay URL (--relay, .hivelane.toml, HIVELANE_RELAY)"
    try:
        with relay_rooms.http_client(DOCTOR_HTTP_TIMEOUT) as client:
            sent = time.time()
            health = client.get(f"{origin}/health")
            received = time.time()
            readyz = client.get(f"{origin}/readyz") if health.status_code == 200 else None
    except httpx.HTTPError as exc:
        checks.append(Check("Relay reachable", "fail", f"{origin}: {exc.__class__.__name__}: {exc}", relay_fix))
        checks.append(Check("Relay protocol compatible", "skip", "relay unreachable"))
        checks.append(Check("Clock in sync with the relay", "skip", "relay unreachable"))
        return checks

    if health.status_code != 200:
        checks.append(
            Check("Relay reachable", "fail", f"{origin}/health answered HTTP {health.status_code}", relay_fix)
        )
        checks.append(Check("Relay protocol compatible", "skip", "relay unhealthy"))
    else:
        checks.append(Check("Relay reachable", "ok", origin))
        checks.append(_protocol_check(readyz, PROTOCOL_VERSION))

    date = health.headers.get("date")
    try:
        relay_time = parsedate_to_datetime(date).timestamp() if date else None
    except (TypeError, ValueError):
        relay_time = None
    if relay_time is None:
        checks.append(Check("Clock in sync with the relay", "skip", "relay sent no Date header"))
    else:
        # The Date header has one-second resolution; compare with the midpoint.
        skew = (sent + received) / 2 - relay_time
        if abs(skew) > MAX_CLOCK_SKEW:
            ahead = "ahead of" if skew > 0 else "behind"
            checks.append(
                Check(
                    "Clock in sync with the relay",
                    "fail",
                    f"your clock is {abs(skew):.0f}s {ahead} the relay's; conflict windows use timestamps",
                    "sync your system clock (Windows: Settings > Time & language > Sync now; macOS/Linux: enable NTP)",
                )
            )
        else:
            checks.append(Check("Clock in sync with the relay", "ok", f"within {MAX_CLOCK_SKEW:.0f}s ({skew:+.1f}s)"))
    return checks


def _protocol_check(readyz: Any, ours: int) -> Check:
    label = "Relay protocol compatible"
    upgrade = "upgrade hivelane: `pipx upgrade hivelane` (or `pip install -U hivelane`)"
    if readyz is None or readyz.status_code != 200:
        code = "no answer" if readyz is None else f"HTTP {readyz.status_code}"
        return Check(label, "fail", f"/readyz: {code}", "the relay may predate protocol versioning; upgrade it")
    try:
        data = readyz.json()
        theirs = data["protocol_version"]
        minimum = data["min_supported_protocol"]
    except (ValueError, KeyError, TypeError):
        return Check(label, "fail", "relay did not report a protocol version", "upgrade the relay")
    if not isinstance(theirs, int) or not isinstance(minimum, int):
        return Check(label, "fail", "relay reported a malformed protocol version", "upgrade the relay")
    if ours < minimum:
        return Check(label, "fail", f"relay needs protocol >= {minimum}; this hivelane speaks {ours}", upgrade)
    detail = f"protocol {ours} (relay speaks {theirs}, accepts >= {minimum})"
    if theirs > ours:
        detail += "; a newer hivelane is available"
    return Check(label, "ok", detail)


def run_doctor_checks(root_arg: Optional[str], port: int) -> list[Check]:
    import platform

    from hivelane import config as cfg
    from hivelane import detect

    checks: list[Check] = []
    version_ok = sys.version_info >= (3, 12)
    checks.append(
        Check(
            "Python >= 3.12",
            "ok" if version_ok else "fail",
            f"Python {platform.python_version()}",
            "install Python 3.12+ and reinstall hivelane (`pipx install --python python3.12 hivelane`)",
        )
    )

    root: Optional[Path] = None
    try:
        root = project_root(root_arg)
        checks.append(Check("Git repository", "ok", str(root)))
    except ConfigError as exc:
        checks.append(
            Check("Git repository", "fail", str(exc), "cd into your project's git checkout, or pass --root PATH")
        )

    config: Optional[HivelaneConfig] = None
    remembered: Optional[tuple[str, str]] = None
    project = cfg.find_project_config(root) if root is not None else cfg.find_project_config()
    if project is None:
        if root is not None:
            try:
                remembered = cfg.room_of_checkout(root, room_config.repo_id_for_root(root))
            except cfg.ConfigFileError as exc:
                checks.append(
                    Check(
                        f"{cfg.PROJECT_FILE} valid",
                        "fail",
                        str(exc),
                        f"fix {cfg.personal_config_path()}, then run `hivelane up`",
                    )
                )
                remembered = None
        if remembered is not None:
            rem_room, rem_relay = remembered
            try:
                base_cfg = cfg.load_config(root)
                has_key = base_cfg.room_key(rem_room, generic_env=False) is not None
                config = cfg.load_config(root, root=root, room=rem_room, relay=rem_relay, e2e=True if has_key else None)
            except cfg.ConfigFileError as exc:
                checks.append(
                    Check(
                        f"{cfg.PROJECT_FILE} valid",
                        "fail",
                        str(exc),
                        f"fix {cfg.personal_config_path()}, then run `hivelane up`",
                    )
                )
            else:
                checks.append(Check(f"{cfg.PROJECT_FILE} / room", "ok", f"remembered room {rem_room} on {rem_relay}"))
        elif not checks or not checks[-1].label.startswith(cfg.PROJECT_FILE):
            checks.append(
                Check(
                    f"{cfg.PROJECT_FILE} found",
                    "fail",
                    "no project config or remembered room",
                    "run `hivelane up` (or `hivelane join <invite-link>`)",
                )
            )
    else:
        try:
            config = cfg.load_config(project.parent)
        except cfg.ConfigFileError as exc:
            checks.append(
                Check(f"{cfg.PROJECT_FILE} valid", "fail", str(exc), f"fix {project}, then run `hivelane up`")
            )
        else:
            if config.room:
                checks.append(Check(f"{cfg.PROJECT_FILE} valid", "ok", f"{project} (room {config.room})"))
            else:
                checks.append(
                    Check(
                        f"{cfg.PROJECT_FILE} valid",
                        "fail",
                        f"{project} sets no room",
                        "run `hivelane up` to create one",
                    )
                )

    claude = detect.get_agent(detect.PRIMARY_AGENT)
    scopes = ([detect.HookScope.project(root)] if root is not None else []) + [detect.HookScope.user()]
    where = [claude.adapter.settings_path(s) for s in scopes if claude.is_installed(s)] if claude.adapter else []
    if where:
        checks.append(Check("Agent hooks installed", "ok", ", ".join(str(p) for p in where)))
    else:
        checks.append(
            Check(
                "Agent hooks installed",
                "fail",
                f"no hivelane hooks in the project's or your global {claude.label} settings",
                "run `hivelane up` (or `hivelane hook install claude-code`)",
            )
        )

    turn_end = _turn_end_check()
    if turn_end is not None:
        checks.append(turn_end)

    checks.append(_token_check())

    svc = cli_common.load_service()
    auth_error = getattr(svc, "DaemonAuthError", None)
    try:
        status = svc.status(port)
    except Exception as exc:  # noqa: BLE001 - only the auth error is expected
        if auth_error is None or not isinstance(exc, auth_error):
            raise
        checks.append(Check("Daemon running", "ok", f"port {port}"))
        checks.append(
            Check(
                "Daemon accepts this token",
                "fail",
                str(exc),
                "use the daemon's HIVELANE_HOME, or `hivelane down` then `hivelane up`",
            )
        )
        checks.append(Check("Repo connected", "skip", "daemon refused the token"))
        status = None
    else:
        if status is None:
            checks.append(
                Check(
                    "Daemon running",
                    "fail",
                    f"nothing answering on 127.0.0.1:{port}",
                    f"run `hivelane up` (logs: {svc.log_path()})",
                )
            )
            checks.append(Check("Repo connected", "skip", "daemon not running"))
        else:
            checks.append(Check("Daemon running", "ok", f"pid {status.get('pid', '?')}, port {port}"))
            checks.append(_repo_check(status, root, port))

    if config is not None and config.e2e:
        checks.append(_e2e_check(config))

    relay = config.relay if config is not None else (os.environ.get(cfg.RELAY_ENV) or cfg.DEFAULT_RELAY)
    checks.append(_transport_check(relay, bool(config is not None and config.insecure)))
    checks.extend(_relay_checks(relay))
    return checks


def _turn_end_check() -> Optional[Check]:
    """The end-of-turn hook autopilot needs. None without it: most people never
    turn autopilot on, and a line about it would read as something missing."""
    from hivelane import adapters, turn_end_hooks
    from hivelane.adapters import base

    found = turn_end_hooks.states()
    if not found:
        return None
    label = "Autopilot hook installed"
    old = [adapters.load(agent).label for agent, state in found.items() if state == "old"]
    if old:
        # Its timeout may be shorter than its wait: the agent would kill the
        # hook and never hear of the task it was given.
        return Check(label, "fail", f"out of date for {', '.join(old)}", "run `hivelane up`")
    return Check(label, "ok", ", ".join(str(adapters.load(agent).settings_path(base.USER_SCOPE)) for agent in found))


def _token_check() -> Check:
    """The per-install secret every daemon client presents (hivelane.auth)."""
    from hivelane import auth

    label = "Daemon token readable"
    path = auth.token_path()
    if not path.exists():
        return Check(label, "skip", f"{path} not created yet (the daemon creates it on start)")
    if auth.read_token(path) is None:
        return Check(
            label,
            "fail",
            f"{path} is unreadable or not a token",
            f"delete {path}, then `hivelane down` and `hivelane up`",
        )
    if os.name != "nt":
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            return Check(label, "fail", f"{path} is readable by other users (mode {mode:o})", f"chmod 600 {path}")
    return Check(label, "ok", str(path))


def _transport_check(relay: str, insecure: bool) -> Check:
    from hivelane.config import transport_problem

    label = "Relay transport encrypted"
    if relay.startswith("wss://"):
        return Check(label, "ok", "wss:// (TLS)")
    if transport_problem(relay, False) is None:
        return Check(label, "ok", "ws:// to this machine (never leaves it)")
    if insecure:
        return Check(
            label,
            "warn",
            f"{relay} is plaintext (allowed by `insecure = true`): paths, diffs and prompts cross the network unencrypted",
        )
    return Check(
        label,
        "fail",
        f"{relay} is plaintext ws:// to another machine",
        "use a wss:// relay, or opt in with `insecure = true` on a trusted network",
    )


def _e2e_check(config: HivelaneConfig) -> Check:
    from hivelane import crypto

    label = "End-to-end room key"
    if not crypto.available():
        return Check(label, "fail", "e2e = true but the `cryptography` package is missing", crypto.INSTALL_HINT)
    source = config.room_key_source()
    if source is None:
        return Check(
            label,
            "fail",
            f"room {config.room} is end-to-end encrypted and this machine has no key for it",
            f"get the key from a teammate and run `hivelane key set {config.room}`",
        )
    return Check(label, "ok", f"from {source}")


def _repo_check(status: dict[str, Any], root: Optional[Path], port: int) -> Check:
    label = "Repo connected"
    if root is None:
        return Check(label, "skip", "no repository")
    entry = find_repo_entry(status, root)
    if entry is None and is_single_room(status):
        # `hivelane join`: one room for every repo on the machine.
        single = (repo_entries(status) or [status])[0]
        if single.get("fatal") or not single.get("connected"):
            return Check(
                label,
                "fail",
                f"single-room `hivelane join` daemon on port {port}: "
                + str(single.get("fatal") or "not connected to the relay"),
                "stop it (Ctrl+C in its terminal), then run `hivelane up`",
            )
        return Check(label, "ok", f"single-room `hivelane join` daemon in room {single.get('room')}")
    if entry is None:
        return Check(label, "fail", "this repo is not registered with the daemon", "run `hivelane up`")
    if entry.get("fatal"):
        return Check(label, "fail", str(entry["fatal"]), "fix the cause above, then run `hivelane up` again")
    if not entry.get("connected"):
        return Check(
            label,
            "fail",
            "registered but not connected to the relay",
            "see the relay checks below; `hivelane status` shows retries",
        )
    return Check(label, "ok", f"room {entry.get('room')} as {entry.get('name')} ({peers_text(entry.get('peers'))})")
