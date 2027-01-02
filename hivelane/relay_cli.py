"""`hivelane relay`: a relay, and the dashboard when a build is found, for a LAN
or a hackathon. The relay itself is server/, imported only once the command
runs (docs/self-hosting.md).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Optional

from hivelane.cli_common import CommandFailed, ConfigError, say

RELAY_EXTRA_INSTALL = 'pip install "hivelane[relay]"'
RELAY_DEFAULT_HOST = "0.0.0.0"
RELAY_DEFAULT_PORT = 8000
RELAY_STATIC_ENV = "HIVELANE_STATIC_DIR"


def relay_missing_module() -> Optional[str]:
    """The first module `hivelane relay` needs but cannot import, or None.

    `server` ships in the wheel; python-dotenv is what the `relay` extra adds.
    """
    import importlib.util

    for module in ("server.main", "dotenv", "fastapi", "uvicorn"):
        try:
            if importlib.util.find_spec(module) is None:
                return module.split(".")[0]
        except (ImportError, ValueError):  # e.g. a stray non-package `server`
            return module.split(".")[0]
    return None


def lan_address() -> Optional[str]:
    """This machine's address on the local network, or None if it has none.

    Connecting a UDP socket sends nothing; it only makes the OS pick the
    interface it would route through.
    """
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1: never actually contacted
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def relay_public_host(bind_host: str, lan: Optional[str]) -> str:
    """The host teammates should dial for a relay bound to `bind_host`."""
    if bind_host in ("0.0.0.0", "::", ""):
        return lan or "localhost"
    if ":" in bind_host and not bind_host.startswith("["):
        return f"[{bind_host}]"
    return bind_host


def relay_join_command(relay_url: str) -> str:
    """The line teammates run to use this relay. A ws:// relay on another
    machine is refused without --insecure (hivelane.config.transport_problem),
    so the line carries it whenever they would need it."""
    import shlex

    from hivelane.config import transport_problem

    command = f"hivelane up --relay {shlex.quote(relay_url)}"
    if transport_problem(relay_url, False):
        command += " --insecure"
    return command


def find_dashboard_build(explicit: Optional[str]) -> Optional[Path]:
    """A built dashboard to serve: --dashboard, $HIVELANE_STATIC_DIR, a build
    bundled at server/static, or a source checkout's frontend/dist."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    candidates = []
    configured = os.environ.get(RELAY_STATIC_ENV, "").strip()
    if configured:
        candidates.append(Path(configured))
    try:
        import server

        package = Path(server.__file__).resolve().parent
        candidates += [package / "static", package.parent / "frontend" / "dist"]
    except (ImportError, TypeError):
        pass
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate.resolve()
    return None


def cmd_relay(args: argparse.Namespace) -> int:
    from hivelane.links import DASHBOARD_ENV

    missing = relay_missing_module()
    if missing is not None:
        raise CommandFailed(
            f"the relay needs the {missing!r} module, which is not installed. "
            f"Install the relay extra: {RELAY_EXTRA_INSTALL}"
        )
    port = args.port
    if not 0 < port < 65536:
        raise ConfigError(f"--port {port} is not a TCP port")

    build = find_dashboard_build(args.dashboard)
    if args.dashboard and (build is None or not (build / "index.html").is_file()):
        raise ConfigError(
            f"--dashboard {args.dashboard}: no index.html there (build it with `npm ci && npm run build` in frontend/)"
        )
    state = Path(args.state).expanduser().resolve() if args.state else None

    # The relay reads its configuration from the environment once, at import.
    # A LAN relay is a development one unless HIVELANE_ENV says otherwise: the
    # bundled dashboard is same-origin, so it needs no CORS_ORIGINS.
    os.environ.setdefault("HIVELANE_ENV", "development")
    if state is not None:
        os.environ["HIVELANE_STATE_PATH"] = str(state)
    if build is not None:
        os.environ[RELAY_STATIC_ENV] = str(build)

    import uvicorn

    from server.main import app

    public = relay_public_host(args.host, lan_address())
    http_base = f"http://{public}:{port}"
    relay_url = f"ws://{public}:{port}/ws"
    say(f"hivelane relay: listening on {args.host}:{port} (Ctrl+C to stop)")
    if args.host in ("127.0.0.1", "localhost", "::1"):
        say("  only this machine can connect; use --host 0.0.0.0 to let teammates in")
    say(f"  teammates run:  {relay_join_command(relay_url)}")
    if relay_join_command(relay_url).endswith(" --insecure"):
        say("                  (--insecure: ws:// is unencrypted, so only on a network you trust;")
        say("                  for TLS, put the relay behind Caddy and use wss://, see docs/self-hosting.md)")
    if build is not None:
        say(f"  dashboard:      {http_base}  (served from {build})")
        say(f"  for `hivelane open` links: export {DASHBOARD_ENV}={http_base}")
    else:
        say("  dashboard:      not bundled; build frontend/ and pass --dashboard frontend/dist")
    if state is not None:
        say(f"  room codes:     saved in {state}")
    else:
        say("  room codes:     in memory (pass --state relay.db to keep them across restarts)")
    say("  anyone who can reach this port and has a room code can join that room")

    try:
        uvicorn.run(app, host=args.host, port=port, log_level=args.log_level)
    except KeyboardInterrupt:
        pass
    say("hivelane relay: stopped")
    return 0


def register(sub: Any) -> None:
    """Add `hivelane relay` to the CLI's parser."""
    relay_cmd = sub.add_parser(
        "relay",
        help="run a relay (and the dashboard, if built) for your LAN or a hackathon",
        description="Run the Hivelane relay in this terminal, serving the bundled dashboard when "
        "a build is found, and print the line teammates use to join it. Needs the relay "
        f"extra: {RELAY_EXTRA_INSTALL}. For an internet-facing deploy, see docs/self-hosting.md.",
    )
    relay_cmd.add_argument(
        "--host",
        default=RELAY_DEFAULT_HOST,
        help=f"interface to listen on (default {RELAY_DEFAULT_HOST}: every interface)",
    )
    relay_cmd.add_argument(
        "--port", type=int, default=RELAY_DEFAULT_PORT, help=f"TCP port (default {RELAY_DEFAULT_PORT})"
    )
    relay_cmd.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="SQLite file that keeps room codes across restarts (default: memory)",
    )
    relay_cmd.add_argument(
        "--dashboard",
        default=None,
        metavar="DIR",
        help=f"built dashboard to serve (default: ${RELAY_STATIC_ENV}, else a frontend/dist next to the relay)",
    )
    relay_cmd.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="uvicorn log level (default info)",
    )
    relay_cmd.set_defaults(func=cmd_relay)
