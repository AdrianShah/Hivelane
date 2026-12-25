"""The desktop bee: the room's state where people already look, for those
who never open the dashboard.

- macOS and Windows: the logo bee in the menu bar or system tray, wings
  beating; an amber or red dot in its corner and a face to match say what
  needs a look (Windows also gives a quiet heads-up when it turns amber or
  red). Both draw it with the same code (hivelane/bee_win.py).
- Linux: a thin colour tab tucked against the right edge of the screen that
  slides out on hover.

One bee however many rooms you are in: it shows the worst one, and its menu
lists each room with its own status, dashboard link and room code.

Design constraints:

- Zero tokens. Nothing here reaches an agent's context; the bee is a separate
  process that reads the local daemon.
- Lightweight. No new dependencies and no browser engine: AppKit through
  `osascript -l JavaScript` on macOS, the Win32 tray through ctypes on Windows
  (hivelane/bee_win.py, a few MB), tkinter on Linux. It polls the daemon's
  GET /bee every BEE_POLL_SECONDS and redraws only on change; the wings flap
  from frames drawn once and cached (on macOS, as PNGs in
  HIVELANE_HOME/bee-art, by hivelane/bee_mac.py).
- Never in the way of an agent. `hivelane up` may be run by an agent in a tool
  call: the bee is started detached with every stdio stream on /dev/null, so
  the agent's command returns at once.

Hiding it: its menu's "Hide the bee" just quits, so the next `hivelane up`
brings it back. "Hide the bee until hivelane bee on" (hold Option on macOS)
also leaves HIVELANE_HOME/bee-hidden, which `hivelane up` respects. `hivelane bee on` always brings it back, and
`hivelane up` and `hivelane status` say so while it is hidden. HIVELANE_BEE=0
or `hivelane bee off` keep it off too; it also stays off on a headless
machine, over SSH and in CI.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any, Optional

ENV_SWITCH = "HIVELANE_BEE"
_OFF = {"0", "false", "no", "off"}
BEE_POLL_SECONDS = 2.0
# The bee quits after the daemon has been unreachable this long.
BEE_GIVE_UP_SECONDS = 300
# How long `hivelane bee on` watches a new bee before calling it on. Drawing
# the frames the first time takes about a second, and a crash comes after it.
START_WATCH_SECONDS = 3.0
# Daemon-side: how a state ranks when several repos are connected.
_RANK = {"off": 0, "connecting": 1, "live": 2, "warn": 3, "block": 4, "error": 5}


# --- state (daemon side, pure) --------------------------------------------------


def bee_state(status: dict[str, Any]) -> dict[str, Any]:
    """What the bee shows, from the daemon's status(). Keys: state
    (off|connecting|live|warn|block|error), label (short text beside the bee,
    "" for none), tip (hover text), root (the repo a click opens, or None),
    room (its code, or None), url (its dashboard, or None), rooms and
    join_requests (pending owner approvals across all rooms, deduplicated).

    The icon is the worst room's: one bee, however many rooms. `rooms` has
    every connected repo, worst first (then by name), each with the same keys
    plus name (the repo's folder), so the menu can list them all; it is
    empty when there are none. With more than one, the tip counts them and
    says which needs a look."""
    raw = status.get("repos")
    repos = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    rooms = [_repo_view(repo) for repo in repos]
    # Stable: equal rank keeps the daemon's order, then names break ties.
    rooms.sort(key=lambda v: (-_RANK[v["state"]], v["name"].lower()))
    if not rooms:
        return {
            "state": "off",
            "label": "",
            "tip": "Hivelane: no room on this machine",
            "root": None,
            "room": None,
            "url": None,
            "rooms": [],
            "join_requests": [],
        }
    worst = rooms[0]
    view = {k: worst[k] for k in ("state", "label", "tip", "root", "room", "url")}
    view["rooms"] = rooms
    join_requests: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for room_view in rooms:
        for req in room_view.get("join_requests") or []:
            rid = req["request_id"]
            if rid not in seen_ids:
                seen_ids.add(rid)
                join_requests.append(req)
    view["join_requests"] = join_requests
    if len(rooms) > 1:
        view["tip"] = _many_tip(rooms)
    return view


def _many_tip(rooms: list[dict[str, Any]]) -> str:
    """Hover text for several rooms: how many, and what the worst one says."""
    needy = [r for r in rooms if r["state"] in ("warn", "block", "error")]
    head = f"Hivelane · {len(rooms)} rooms"
    if not needy:
        return f"{head}\nAll clear."
    worst = needy[0]
    lines = str(worst["tip"]).split("\n")
    detail = lines[1] if len(lines) > 1 else lines[0]
    more = f" (+{len(needy) - 1} more)" if len(needy) > 1 else ""
    return f"{head} · {len(needy)} need{'s' if len(needy) == 1 else ''} a look\n{worst['room'] or '?'} ({worst['name']}): {detail}{more}"


def _join_requests_for(repo: dict[str, Any], room: Optional[str]) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    for req in repo.get("join_requests") or []:
        if not isinstance(req, dict):
            continue
        rid = str(req.get("request_id") or "")
        if not rid:
            continue
        reqs.append(
            {
                "request_id": rid,
                "room": room or "",
                "name": str(req.get("name") or "someone"),
                "agent": str(req.get("agent") or "unknown"),
            }
        )
    return reqs


def _repo_view(repo: dict[str, Any]) -> dict[str, Any]:
    view = _repo_state(repo)
    # What a click on the bee needs: the room's code and its dashboard link.
    room, relay = repo.get("room"), repo.get("relay")
    view["room"] = str(room) if room else None
    root = repo.get("root")
    view["name"] = Path(str(root)).name if root else str(room or "?")
    view["url"] = None
    view["join_requests"] = _join_requests_for(repo, view["room"])
    if room and isinstance(relay, str):
        from hivelane.links import room_url

        view["url"] = room_url(relay, str(room))
    return view


def _repo_state(repo: dict[str, Any]) -> dict[str, Any]:
    room = str(repo.get("room") or "?")
    root = repo.get("root")
    peers = repo.get("peers")
    agents = (len(peers) if isinstance(peers, list) else 0) + 1
    head = f"Hivelane · {room} · {agents} agent{'s' if agents != 1 else ''}"
    if repo.get("fatal"):
        return {"state": "error", "label": "stopped", "tip": f"Hivelane · {room}: stopped ({repo.get('fatal')})", "root": root}
    if not repo.get("connected"):
        if repo.get("awaiting_approval"):
            return {
                "state": "warn",
                "label": "waiting",
                "tip": f"Hivelane · {room}\nwaiting for the owner to let you in",
                "root": root,
            }
        return {"state": "connecting", "label": "", "tip": f"Hivelane · {room}: connecting", "root": root}
    held = repo.get("held") if isinstance(repo.get("held"), int) else 0
    raw_alert = repo.get("alert")
    alert: Optional[dict[str, Any]] = raw_alert if isinstance(raw_alert, dict) else None
    kind = alert.get("kind") if alert else None
    if held or kind == "block":
        where = _where(alert) if kind == "block" else ""
        label = f"{held} held" if held else "edit held"
        return {"state": "block", "label": label, "tip": f"{head}\nAn edit is held{where}. Click for the dashboard.", "root": root}
    if kind == "warn":
        return {"state": "warn", "label": "overlap", "tip": f"{head}\nSomeone is nearby{_where(alert)}.", "root": root}
    if kind == "nudge" and alert is not None:
        text = str(alert.get("text") or "you were pinged")
        return {"state": "warn", "label": "pinged", "tip": f"{head}\n{text[:1].upper()}{text[1:]}", "root": root}
    requests = _join_requests_for(repo, room)
    if requests:
        detail = (
            f"{requests[0]['name']} wants to join {room}"
            if len(requests) == 1
            else f"{len(requests)} people want to join {room}"
        )
        return {"state": "warn", "label": f"{len(requests)} waiting", "tip": f"{head}\n{detail}", "root": root}
    # Teammates' negotiation messages held for this person's approval: a
    # count only, never their content.
    pending = repo.get("approvals_pending") if isinstance(repo.get("approvals_pending"), int) else 0
    if pending > 0:
        noun = "message" if pending == 1 else "messages"
        return {
            "state": "warn",
            "label": f"{pending} to approve",
            "tip": f"{head}\n{pending} teammate {noun} await your approval: run `hivelane requests`.",
            "root": root,
        }
    return {"state": "live", "label": "", "tip": f"{head}\nAll clear.", "root": root}


def _where(alert: Optional[dict[str, Any]]) -> str:
    if not alert:
        return ""
    path = str(alert.get("file_path") or "")
    others = [str(o) for o in alert.get("others") or []][:3]
    out = f" on {path}" if path else ""
    if others:
        out += f" ({', '.join(others)})"
    return out



# --- process management (CLI side) ----------------------------------------------


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "1").strip().lower() not in _OFF


def headless_reason() -> Optional[str]:
    """Why there is no desktop to draw on, or None when there is one."""
    if os.environ.get("CI"):
        return "CI"
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return "an SSH session"
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no display"
    return None


def _home() -> Path:
    from hivelane.config import hivelane_home

    return hivelane_home()


def pid_path() -> Path:
    return _home() / "bee.pid"


def hidden_path() -> Path:
    """Present while the person hid the bee (its "Hide" menu item or
    `hivelane bee off`): `hivelane up` then leaves it off."""
    return _home() / "bee-hidden"


def running_pid() -> Optional[int]:
    try:
        pid = int(pid_path().read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    return pid if _alive(pid) else None


def _alive(pid: int) -> bool:
    """Whether process `pid` is still running."""
    if sys.platform == "win32":
        # os.kill(pid, 0) is no liveness probe on Windows: signal 0 is
        # CTRL_C_EVENT there, and it fails (WinError 87) for a live process.
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: it exists, just not ours
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def style() -> str:
    """Where the bee lives here: "menubar" (macOS), "tray" (Windows) or
    "edge" (Linux: a tab on the right edge of the screen)."""
    if sys.platform == "darwin":
        return "menubar"
    if sys.platform == "win32":
        return "tray"
    return "edge"


def command(port: int) -> Optional[list[str]]:
    """The argv that runs the bee on this platform, or None when it has no
    way to draw one."""
    from hivelane.auth import token_path

    hivelane = shutil.which("hivelane") or _beside_python("hivelane.exe") or ""
    args = [str(port), str(token_path()), hivelane, str(_home())]
    if sys.platform == "darwin":
        if shutil.which("osascript") is None:
            return None
        script = _home() / "bee.js"
        _write_if_changed(script, MAC_SCRIPT)
        # bee_mac.py draws the frames (once per drawing version), then execs
        # osascript on bee.js: same pid, so bee.pid still names the bee.
        return [sys.executable, "-I", "-S", str(Path(__file__).with_name("bee_mac.py")), str(script), *args]
    if sys.platform == "win32":
        return [_windowless_python(), "-I", "-S", str(Path(__file__).with_name("bee_win.py")), *args]
    try:
        import tkinter  # noqa: F401
    except ImportError:
        return None
    return [sys.executable, "-m", "hivelane.bee", *args]


def _beside_python(name: str) -> Optional[str]:
    """`name` in this interpreter's Scripts folder (a venv install whose
    Scripts folder is not on PATH), or None."""
    path = Path(sys.executable).with_name(name)
    return str(path) if path.is_file() else None


def _windowless_python() -> str:
    """pythonw.exe of the base interpreter. Not the venv's: that one is a
    launcher that starts the real interpreter as a second process, which
    doubles the bee's memory and leaves the pid file pointing at the launcher.
    The bee only needs the standard library, so the base one will do."""
    base = Path(getattr(sys, "_base_executable", "") or sys.executable)
    for candidate in (base.with_name("pythonw.exe"), Path(sys.executable).with_name("pythonw.exe")):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _write_if_changed(path: Path, text: str) -> None:
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        # No copy yet (or an unreadable one): write it below.
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


WHERE = {"menubar": "in the menu bar", "tray": "in the system tray", "edge": "on the right edge of the screen"}


def start(port: int, *, force: bool = False) -> str:
    """Start the bee unless it runs already. Returns one short line for the
    CLI. Detached and silent: it must never hold an agent's tool call open.
    force (`hivelane bee on`) clears an earlier "Hide"."""
    if not enabled():
        return f"off ({ENV_SWITCH}=0)"
    reason = headless_reason()
    if reason:
        return f"off ({reason})"
    if force:
        hidden_path().unlink(missing_ok=True)
    elif hidden_path().exists():
        return "off (you hid it; `hivelane bee on` brings it back)"
    where = WHERE[style()]
    if running_pid() is not None:
        return f"on, {where}"
    argv = command(port)
    if argv is None:
        return "off (this system has no way to draw it; tkinter missing?)"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        with _open_log() as errors:
            proc = subprocess.Popen(argv, **{**kwargs, "stderr": errors})  # noqa: S603 - fixed argv
    except OSError as exc:
        return f"off (could not start: {exc.__class__.__name__})"
    pid_path().parent.mkdir(parents=True, exist_ok=True)
    pid_path().write_text(str(proc.pid))
    if force and _died(proc):
        return f"off (it stopped right after starting; see {log_path()})"
    return f"on, {where}"


def log_path() -> Path:
    """What the last bee printed before it stopped: the only trace of a crash,
    since it runs detached."""
    return _home() / "logs" / "bee.log"


def _open_log() -> IO[bytes]:
    try:
        log_path().parent.mkdir(parents=True, exist_ok=True)
        return log_path().open("wb")
    except OSError:
        return open(os.devnull, "wb")


def _died(proc: "subprocess.Popen[bytes]") -> bool:
    """Whether a bee just started is already gone. Only `hivelane bee on` waits
    for this: a person asked and is reading the answer, while `hivelane up`
    may be an agent's tool call."""
    try:
        proc.wait(timeout=START_WATCH_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    pid_path().unlink(missing_ok=True)
    return True


def describe() -> str:
    """The bee's state in a few words for `hivelane bee` and `hivelane
    status`, with how to bring it back when it is not showing."""
    if running_pid() is not None:
        return f"on, {WHERE[style()]}"
    if not enabled():
        return f"off ({ENV_SWITCH}=0)"
    if hidden_path().exists():
        return "hidden (`hivelane bee on` brings it back)"
    reason = headless_reason()
    if reason:
        return f"off ({reason})"
    return "off (`hivelane bee on` starts it)"


def stop(*, hide: bool = False) -> bool:
    """Stop the bee; hide also keeps `hivelane up` from starting it again."""
    if hide:
        hidden_path().parent.mkdir(parents=True, exist_ok=True)
        hidden_path().touch()
    pid = running_pid()
    # The pid file goes either way; a missing one just means nothing ran.
    pid_path().unlink(missing_ok=True)
    if pid is None:
        return False
    try:
        if sys.platform == "win32":
            # Ask first (WM_CLOSE), so the bee removes its own tray icon; a
            # forced kill leaves a dead icon in the tray until the mouse
            # passes over it.
            subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True, check=False)  # noqa: S603,S607
            for _ in range(20):
                if not _alive(pid):
                    return True
                time.sleep(0.1)
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)  # noqa: S603,S607
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


# --- Linux: a tab on the screen edge (tkinter) -------------------------------------

COLORS = {
    "live": "#2FA36B",
    "warn": "#F5A524",
    "block": "#E5484D",
    "error": "#E5484D",
    "connecting": "#8A8D93",
    "off": "#5B5E66",
}
EDGE_PEEK = 8  # px of the tab left on screen while it is tucked away
EDGE_OPEN = 240
EDGE_HEIGHT = 64


def fetch_view(port: int, token_file: str, timeout: float = 1.0) -> Any:
    """The daemon's GET /bee, sent only once the listener on `port` has proved
    it holds the install token (hivelane.auth.verify_daemon), so another local
    user who took the port never receives it. Raises OSError when nothing
    answers or the listener cannot prove itself, ValueError on a bad reply."""
    import json
    import urllib.request

    from hivelane import auth

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    token = auth.read_token(Path(token_file))
    if not auth.verify_daemon(opener, base, timeout, token):
        raise OSError(f"the process at {base} did not prove it is the hivelane daemon")
    req = urllib.request.Request(f"{base}/bee", headers={auth.TOKEN_HEADER: token or ""})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def run_edge(port: int, token_file: str, hivelane: str, home: str) -> None:  # pragma: no cover - needs a display
    """A colour tab tucked against the right edge of the screen: only a
    EDGE_PEEK-px strip in the state's colour shows; hovering slides it out to
    the room's status; clicking opens the dashboard; dragging moves it up or
    down (remembered)."""
    import time
    import tkinter as tk

    spot = Path(home) / "bee-edge.txt"
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    try:
        y = int(spot.read_text().strip())
    except (OSError, ValueError):
        y = screen_h // 3
    canvas = tk.Canvas(root, width=EDGE_OPEN, height=EDGE_HEIGHT, bg="#0B0B0C", highlightthickness=0)
    canvas.pack()
    state: dict[str, Any] = {"view": {"state": "off", "label": "", "tip": "", "root": None}, "open": False, "fails_since": None, "drag": None, "moved": False, "y": y}

    def place() -> None:
        width = EDGE_OPEN if state["open"] else EDGE_PEEK
        root.geometry(f"{width}x{EDGE_HEIGHT}+{screen_w - width}+{state['y']}")

    def draw() -> None:
        canvas.delete("all")
        view = state["view"]
        tone = COLORS.get(view["state"], COLORS["off"])
        canvas.create_rectangle(0, 0, EDGE_PEEK, EDGE_HEIGHT, fill=tone, width=0)
        if not state["open"]:
            return
        lines = str(view.get("tip") or "").split("\n")
        canvas.create_text(EDGE_PEEK + 14, 18, anchor="w", fill="#F5F5F7", font=("TkDefaultFont", 10, "bold"), text=lines[0][:34])
        canvas.create_text(EDGE_PEEK + 14, 40, anchor="w", fill=tone, font=("TkDefaultFont", 10), text=(view.get("label") or (lines[1] if len(lines) > 1 else ""))[:34])

    def poll() -> None:
        try:
            view = fetch_view(port, token_file)
            state["fails_since"] = None
        except (OSError, ValueError):
            state["fails_since"] = state["fails_since"] or time.time()
            if time.time() - state["fails_since"] > BEE_GIVE_UP_SECONDS:
                root.destroy()
                return
            view = {"state": "off", "label": "", "tip": "Hivelane is not running", "root": None}
        if view != state["view"]:
            state["view"] = view
            draw()
        root.after(int(BEE_POLL_SECONDS * 1000), poll)

    def enter(_event: Any) -> None:
        state["open"] = True
        place()
        draw()

    def leave(_event: Any) -> None:
        if state["drag"] is None:
            state["open"] = False
            place()
            draw()

    def press(event: Any) -> None:
        state["drag"] = event.y_root - state["y"]
        state["moved"] = False

    def motion(event: Any) -> None:
        state["y"] = max(0, min(screen_h - EDGE_HEIGHT, event.y_root - state["drag"]))
        state["moved"] = True
        place()

    def release(_event: Any) -> None:
        state["drag"] = None
        if state["moved"]:
            try:
                spot.write_text(str(state["y"]))
            except OSError:
                # Not remembered across restarts; the tab still moved.
                pass
        elif hivelane and state["view"].get("root"):
            subprocess.Popen([hivelane, "open", "--root", state["view"]["root"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603

    canvas.bind("<Enter>", enter)
    canvas.bind("<Leave>", leave)
    canvas.bind("<ButtonPress-1>", press)
    canvas.bind("<B1-Motion>", motion)
    canvas.bind("<ButtonRelease-1>", release)
    place()
    draw()
    poll()
    root.mainloop()


# --- macOS: a menu bar item (AppKit through JavaScript for Automation) -------------

MAC_SCRIPT = r"""
// Hivelane bee (macOS): the logo bee in the menu bar, beside the other
// background apps. Written by hivelane/bee.py; started by hivelane/bee_mac.py,
// which draws the frames first (the Windows bee's drawing, hivelane/bee_win.py)
// and then runs
// `osascript -l JavaScript bee.js PORT TOKEN_FILE HIVELANE HOME ART FRAMES POSES`.
ObjC.import('Cocoa');

const POLL = 2.0, GIVE_UP = 300, PT = 18;
// Seconds per wing-beat frame, by state; absent = wings at rest (bee_win.FRAME_MS).
const BEAT = { live: 0.09, connecting: 0.14, warn: 0.045, block: 0.04 };
// While nothing needs a look, one beat then a rest this many seconds: a sign
// of life that costs next to nothing (every frame crosses the JS-AppKit
// bridge, so a nonstop calm flap would cost several percent of a core).
const PAUSE = { live: 8, connecting: 8 };
const TONE = { live: '#2FA36B', warn: '#F5A524', block: '#E5484D', error: '#E5484D', connecting: '#8A8D93', off: '#8A8D93' };
let view = { state: 'off', label: '', tip: 'Hivelane is starting', root: null, room: null, url: null, rooms: [], join_requests: [] };
let shown = '', failsSince = null, item = null, ticker = null, beater = null, waker = null, beatState = null, frame = 0, args = [];
// Person (room, name, agent) -> when we last announced them. Each ask has a
// new request id (the daemon asks again whenever the relay's 5-minute hold
// runs out), so notifications go by person: once, then quiet for an hour.
const REMIND_MS = 3600 * 1000;
let announced = {};
const asker = (req) => [req.room || '', req.name || '', req.agent || ''].join('\u0000');
let FRAMES = 12, POSES = 7;
const images = {};

const C = (hex, a) => {
  const n = parseInt(hex.slice(1), 16);
  return $.NSColor.colorWithSRGBRedGreenBlueAlpha(((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, a === undefined ? 1 : a);
};

function readText(path) {
  const s = $.NSString.stringWithContentsOfFileEncodingError(path, $.NSUTF8StringEncoding, null);
  return s.isNil() ? null : s.js;
}

// SHA-256 and HMAC over ASCII strings (the token and the nonce), in plain
// JavaScript: JXA has no crypto of its own. Returns lowercase hex.
function sha256(bytes) {
  const K = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const H = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const msg = bytes.slice();
  const bits = bytes.length * 8;
  msg.push(0x80);
  while (msg.length % 64 !== 56) msg.push(0);
  for (let i = 7; i >= 0; i--) msg.push(i > 3 ? 0 : (bits >>> (i * 8)) & 255);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  const W = new Array(64);
  for (let off = 0; off < msg.length; off += 64) {
    for (let t = 0; t < 16; t++) {
      W[t] = (msg[off + 4 * t] << 24) | (msg[off + 4 * t + 1] << 16) | (msg[off + 4 * t + 2] << 8) | msg[off + 4 * t + 3];
    }
    for (let t = 16; t < 64; t++) {
      const s0 = rotr(W[t - 15], 7) ^ rotr(W[t - 15], 18) ^ (W[t - 15] >>> 3);
      const s1 = rotr(W[t - 2], 17) ^ rotr(W[t - 2], 19) ^ (W[t - 2] >>> 10);
      W[t] = (W[t - 16] + s0 + W[t - 7] + s1) | 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let t = 0; t < 64; t++) {
      const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K[t] + W[t]) | 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    [a, b, c, d, e, f, g, h].forEach((v, i) => { H[i] = (H[i] + v) | 0; });
  }
  const out = [];
  H.forEach((v) => { for (let i = 3; i >= 0; i--) out.push((v >>> (i * 8)) & 255); });
  return out;
}

function hmacHex(key, text) {
  const ascii = (s) => Array.from(s, (ch) => ch.charCodeAt(0) & 255);
  let k = ascii(key);
  if (k.length > 64) k = sha256(k);
  while (k.length < 64) k.push(0);
  const inner = sha256(k.map((b) => b ^ 0x36).concat(ascii(text)));
  return sha256(k.map((b) => b ^ 0x5c).concat(inner)).map((b) => (b < 16 ? '0' : '') + b.toString(16)).join('');
}

// The daemon proves it holds the token before the bee sends it: GET
// /health?nonce=<32 hex> without the token, answered with
// HMAC-SHA256(token, 'hivelane-daemon-proof:' + nonce) (hivelane/auth.py).
// Anything else on the port (another user's process that took it) gets
// nothing, and the bee shows Hivelane as not running.
function proveDaemon(token, timeout) {
  if (!token || !/^[\x21-\x7e]+$/.test(token)) return false;
  // A UUID is 122 random bits from the system's secure generator.
  const nonce = $.NSUUID.UUID.UUIDString.js.replace(/-/g, '').toLowerCase();
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/health?nonce=' + nonce), 1, timeout);
  const data = $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  if (data.isNil()) return false;
  let reply = null;
  try { reply = JSON.parse($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js); } catch (e) { return false; }
  const proof = reply && typeof reply.proof === 'string' ? reply.proof : '';
  const want = hmacHex(token, 'hivelane-daemon-proof:' + nonce);
  let diff = proof.length ^ want.length;
  for (let i = 0; i < want.length; i++) diff |= (proof.charCodeAt(i) | 0) ^ want.charCodeAt(i);
  return diff === 0;
}

function fetchView() {
  const token = (readText(args[1]) || '').trim();
  if (!proveDaemon(token, 1.0)) return null;
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/bee'), 1, 1.0);
  req.setValueForHTTPHeaderField(token, 'X-Hivelane-Token');
  const data = $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  if (data.isNil()) return null;
  try { return JSON.parse($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js); } catch (e) { return null; }
}

function dark() {
  try { return item.button.effectiveAppearance.name.js.indexOf('Dark') >= 0; } catch (e) { return false; }
}

// A plain dot in the state's colour: only if the drawn frames are missing.
function dot(state, size) {
  const img = $.NSImage.alloc.initWithSize($.NSMakeSize(size, size));
  img.lockFocus;
  C(TONE[state] || TONE.off).setFill;
  $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(size * 0.25, size * 0.25, size * 0.5, size * 0.5)).fill;
  img.unlockFocus;
  return img;
}

// The bee for a state at a pose of the beat (0 = wings open, at rest), in
// the palette that suits the menu bar, `size` points square.
function bee(state, pose, size) {
  const key = [state, pose, dark() ? 'dark' : 'light', size].join('-');
  if (images[key]) return images[key];
  let img = null;
  if (args[4]) {
    const loaded = $.NSImage.alloc.initWithContentsOfFile(args[4] + '/' + state + '-' + (dark() ? 'dark' : 'light') + '-' + pose + '.png');
    if (!loaded.isNil()) { loaded.setSize($.NSMakeSize(size, size)); img = loaded; }
  }
  img = img || dot(state, size);
  img.setTemplate(false);
  images[key] = img;
  return img;
}

function pose() {
  return BEAT[view.state] ? Math.min(frame, FRAMES - frame) % POSES : 0;
}

function flapping() {
  beater = $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(BEAT[view.state], ticker, 'flap:', null, true);
}

// Wings beat like the web bee's and the Windows one's: nonstop and fast when
// amber or red, now and then when clear, folded when the daemon is away.
function beat() {
  if (beatState === view.state) return;
  beatState = view.state;
  if (beater) { beater.invalidate; beater = null; }
  if (waker) { waker.invalidate; waker = null; }
  frame = 0;
  if (BEAT[view.state]) flapping();
}

function menuItem(title, action, value) {
  const m = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(title, action || null, '');
  if (action) m.setTarget(ticker);
  if (value) m.setRepresentedObject($(value));
  return m;
}

function info(menu, text) {
  (text || 'Hivelane').split('\n').forEach((line) => menu.addItem(menuItem(line, null)));
}

// What you can do about one room: open its dashboard, copy its code.
function roomActions(menu, room) {
  const open = menuItem('Open the dashboard', 'openDashboard:', room.url || room.root || '');
  if (!room.url && !(args[2] && room.root)) open.setTarget(null);
  menu.addItem(open);
  const copy = menuItem(room.room ? 'Copy room code ' + room.room : 'Copy room code', room.room ? 'copyCode:' : null, room.room);
  menu.addItem(copy);
}

function joinRequestMenu(req) {
  const room = req.room || view.room || '?';
  const title = (req.name || 'Someone') + ' wants to join ' + room;
  const row = menuItem(title, null);
  const sub = $.NSMenu.alloc.init;
  sub.addItem(menuItem('Let in', 'approveJoin:', req.request_id));
  sub.addItem(menuItem('Turn away', 'denyJoin:', req.request_id));
  row.setSubmenu(sub);
  return row;
}

function buildMenu() {
  const menu = $.NSMenu.alloc.init;
  const joinReqs = view.join_requests || [];
  if (joinReqs.length > 0) {
    joinReqs.forEach((req) => {
      if (req && req.request_id) menu.addItem(joinRequestMenu(req));
    });
    menu.addItem($.NSMenuItem.separatorItem);
  }
  const rooms = view.rooms || [];
  if (rooms.length > 1) {
    // In several rooms at once: one line each, worst first, with its own
    // bee; hover for its status and what to do about it.
    info(menu, view.tip);
    menu.addItem($.NSMenuItem.separatorItem);
    // The room that needs a look most (the one the tip names), one click away.
    const open = menuItem('Open the dashboard (' + (view.room || '?') + ')', 'openDashboard:', view.url || view.root || '');
    if (!view.url && !(args[2] && view.root)) open.setTarget(null);
    menu.addItem(open);
    menu.addItem($.NSMenuItem.separatorItem);
    rooms.forEach((room) => {
      const said = room.label || (room.state === 'live' ? 'all clear' : room.state);
      const row = menuItem((room.room || '?') + ' · ' + room.name + ' — ' + said, null);
      row.setImage(bee(room.state, 0, 16));
      const sub = $.NSMenu.alloc.init;
      info(sub, room.tip);
      sub.addItem($.NSMenuItem.separatorItem);
      roomActions(sub, room);
      row.setSubmenu(sub);
      menu.addItem(row);
    });
  } else {
    info(menu, view.tip);
    menu.addItem($.NSMenuItem.separatorItem);
    roomActions(menu, view);
  }
  menu.addItem($.NSMenuItem.separatorItem);
  // A click hides it for now: the next `hivelane up` brings it back, so a
  // stray click costs nothing. Holding Option turns it into hiding it until
  // `hivelane bee on`.
  menu.addItem(menuItem('Hide the bee', 'hideForNow:'));
  const forGood = menuItem('Hide the bee until hivelane bee on', 'hideForGood:');
  forGood.setKeyEquivalentModifierMask(1 << 19); // NSEventModifierFlagOption
  forGood.setAlternate(true);
  menu.addItem(forGood);
  item.setMenu(menu);
}

// text with attrs. Filled in after `new`, not alloc.initWithStringAttributes:
// on macOS 27 JavaScript for Automation finds no init methods on what
// NSAttributedString's alloc returns, and the throw ended the whole bee.
function styled(text, attrs) {
  const out = $.NSMutableAttributedString.new;
  out.mutableString.setString(text);
  out.setAttributesRange(attrs, $.NSMakeRange(0, out.length));
  return out;
}

function render() {
  const key = JSON.stringify([view, dark()]);
  if (key === shown) return;
  shown = key;
  const button = item.button;
  button.setImage(bee(view.state, pose(), PT));
  button.setImagePosition(view.label ? 2 : 1); // image left of the title, or image only
  if (view.label) {
    const font = $.NSFont.monospacedDigitSystemFontOfSizeWeight(12, 0.23);
    const attrs = $.NSDictionary.dictionaryWithObjectsForKeys($([font, C(TONE[view.state] || TONE.off)]), $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
    button.setAttributedTitle(styled(' ' + view.label, attrs));
  } else {
    button.setTitle('');
  }
  button.setToolTip(view.tip || '');
  buildMenu();
  beat();
}

function notify(text) {
  try {
    const sa = Application.currentApplication();
    sa.includeStandardAdditions = true;
    sa.displayNotification(text, { withTitle: 'Hivelane' });
  } catch (e) {
    // No notification permission: the bee still hides.
  }
}

function notifyRequests() {
  const now = Date.now();
  (view.join_requests || []).forEach((req) => {
    if (!req || !req.request_id) return;
    const key = asker(req);
    if (announced[key] && now - announced[key] < REMIND_MS) return;
    announced[key] = now;
    notify((req.name || 'Someone') + ' wants to join ' + (req.room || view.room || 'your room'));
  });
}

function decideJoin(requestId, approve) {
  if (!requestId) return;
  // Answered: if they ask again later, that is news.
  (view.join_requests || []).forEach((req) => { if (req && req.request_id === requestId) delete announced[asker(req)]; });
  const token = (readText(args[1]) || '').trim();
  if (!proveDaemon(token, 2.0)) { tick(); return; }
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/rooms/decide'), 1, 2.0);
  req.setHTTPMethod('POST');
  req.setValueForHTTPHeaderField(token, 'X-Hivelane-Token');
  req.setValueForHTTPHeaderField('application/json', 'Content-Type');
  const body = $.NSString.stringWithString(JSON.stringify({ request_id: requestId, approve: !!approve }));
  req.setHTTPBody(body.dataUsingEncoding($.NSUTF8StringEncoding));
  $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  tick();
}

function quit() {
  $.NSStatusBar.systemStatusBar.removeStatusItem(item);
  $.NSApplication.sharedApplication.terminate(null);
}

ObjC.registerSubclass({
  name: 'HivelaneBeeTicker',
  superclass: 'NSObject',
  methods: {
    'poll:': { types: ['void', ['id']], implementation: function () { tick(); } },
    'flap:': {
      types: ['void', ['id']],
      implementation: function () {
        frame = (frame + 1) % FRAMES;
        item.button.setImage(bee(view.state, pose(), PT));
        if (frame === 0 && PAUSE[view.state] && beater) {
          beater.invalidate; beater = null;
          waker = $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(PAUSE[view.state], ticker, 'wake:', null, false);
        }
      },
    },
    'wake:': {
      types: ['void', ['id']],
      implementation: function () {
        waker = null;
        if (BEAT[view.state] && !beater) flapping();
      },
    },
    'openDashboard:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        const target = sender.representedObject.js || '';
        if (/^https?:\/\//.test(target)) {
          $.NSWorkspace.sharedWorkspace.openURL($.NSURL.URLWithString(target));
        } else if (args[2] && target) {
          $.NSTask.launchedTaskWithLaunchPathArguments(args[2], $(['open', '--root', target]));
        }
      },
    },
    'copyCode:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        const board = $.NSPasteboard.generalPasteboard;
        board.clearContents;
        board.setStringForType(sender.representedObject, $.NSPasteboardTypeString);
      },
    },
    'approveJoin:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        decideJoin(sender.representedObject.js || '', true);
      },
    },
    'denyJoin:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        decideJoin(sender.representedObject.js || '', false);
      },
    },
    'hideForNow:': {
      types: ['void', ['id']],
      implementation: function () {
        notify('The bee is hidden until the next hivelane up. Run hivelane bee on to bring it back now.');
        quit();
      },
    },
    'hideForGood:': {
      types: ['void', ['id']],
      implementation: function () {
        $('').writeToFileAtomicallyEncodingError(args[3] + '/bee-hidden', true, $.NSUTF8StringEncoding, null);
        notify('The bee is hidden. Run hivelane bee on to bring it back.');
        quit();
      },
    },
  },
});

function tick() {
  const next = fetchView();
  if (next === null) {
    failsSince = failsSince || Date.now();
    if (Date.now() - failsSince > GIVE_UP * 1000) quit();
  } else {
    failsSince = null;
  }
  view = next || { state: 'off', label: '', tip: 'Hivelane is not running', root: null, room: null, url: null, rooms: [], join_requests: [] };
  notifyRequests();
  render();
}

function run(argv) {
  args = argv;
  FRAMES = parseInt(args[5], 10) || FRAMES;
  POSES = parseInt(args[6], 10) || POSES;
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy(1); // accessory: no Dock icon
  ticker = $.HivelaneBeeTicker.alloc.init;
  item = $.NSStatusBar.systemStatusBar.statusItemWithLength(-1); // variable length
  tick();
  $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(POLL, ticker, 'poll:', null, true);
  app.run;
}
"""


# --- Windows: a system tray icon (hivelane/bee_win.py, ctypes) -------------------
#
# Kept in its own file: it runs as `pythonw -I -S bee_win.py ...`, standard
# library only, so it stays a few MB.


def main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover - needs a display
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 4:
        print("usage: python -m hivelane.bee PORT TOKEN_FILE HIVELANE HOME", file=sys.stderr)
        return 2
    run_edge(int(args[0]), args[1], args[2], args[3])
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
