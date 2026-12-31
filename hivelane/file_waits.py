"""Our places in line for files teammates hold, and who is waiting for ours.

The relay runs the queues (server/file_queue.py): an edit check on a taken
file puts us in line, and file_released says it is our turn. This is the
daemon's side of one connection: which sessions wait for which file, the note
the agent reads when its turn comes, `hivelane wait`, and telling our own
agent that a teammate's is waiting.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

from hivelane.bounded import bounded_put
from hivelane.events import EventAck
from hivelane.protocol import FileRequest

if TYPE_CHECKING:
    from hivelane.room_connection import RoomConnection

# Mirrors server/file_queue.py RELEASE_GRACE_SECONDS: how long the relay keeps
# a released file for us before offering it to the next in line, so a file_released older than this no longer means "go".
RELEASE_GRACE = 10.0
# A file_released note is still shown on the session's next pre_edit for this long.
RELEASE_NOTE_TTL = 60.0
# Files whose queue state (our place in line, a release) is remembered.
QUEUE_MEMORY = 256
# One POST /wait holds at most this long; `hivelane wait` polls in slices.
WAIT_SLICE_MAX = 30.0


class FileWaits:
    """One connection's file queues. Files are keyed by (repo_id, path key).

    The connection is asked whether it is live, to send, to open an encrypted
    room's paths, and to keep a note for a session."""

    def __init__(self, conn: "RoomConnection") -> None:
        self._conn = conn
        # (repo_id, path key) -> our place in line for a teammate's file:
        # {"position", "sessions", "since"}.
        self.queued: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # (repo_id, path key) -> a file_released not yet used: {"at", "sessions"}.
        self._released: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # (repo_id, path key) -> the session that last edited it through us,
        # i.e. who a teammate's file_requested is about.
        self.last_editor: OrderedDict[tuple[str, str], str] = OrderedDict()
        # `hivelane wait` callers: (repo_id, path key) -> futures resolved with
        # how the file came free ("released" or "allowed").
        self._waiters: dict[tuple[str, str], list[asyncio.Future[str]]] = {}

    # --- what happened to a file --------------------------------------------------

    def reset(self) -> None:
        """A new link: our places in the relay's queues were the old one's."""
        self.queued.clear()
        self._released.clear()

    def edited(self, repo_id: str, rel: str, session_id: str) -> None:
        bounded_put(self.last_editor, (repo_id, rel), session_id, QUEUE_MEMORY)

    def in_line(self, key: tuple[str, str], session_id: str, position: int) -> None:
        """A blocked edit put us in line for key's file."""
        queued = self.queued.get(key) or {"sessions": set(), "since": time.time()}
        queued["sessions"].add(session_id)
        queued["position"] = position
        bounded_put(self.queued, key, queued, QUEUE_MEMORY)

    def allowed(self, key: tuple[str, str]) -> None:
        """Ours now (or never contested): out of line, and anyone running
        `hivelane wait` on it can stop."""
        self.queued.pop(key, None)
        self._resolve(key, "allowed")

    def release_note(
        self, repo_id: str, rel: str, session_id: str, ack: EventAck
    ) -> Optional[str]:
        """The "it's your turn" note for the first pre_edit of a file the relay released
        to us, by a session that was waiting for it (any session, when the
        release answered a `hivelane wait`). Used up either way; a block means
        a holder came back, and the relay's answer stands."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if released is None:
            return None
        sessions = released["sessions"]
        if sessions and session_id not in sessions:
            return None
        self._released.pop(key, None)
        if ack.decision == "block" or time.time() - released["at"] > RELEASE_NOTE_TTL:
            return None
        if released.get("reason") == "owner":
            return f"the room owner let you go first on {rel}, it's your turn"
        return f"{rel} was released to you, it's your turn"

    def _resolve(self, key: tuple[str, str], how: str) -> None:
        for future in self._waiters.pop(key, []):
            if not future.done():
                future.set_result(how)

    def _frame_path(self, data: dict[str, Any]) -> str:
        """A queue frame's file_path as a repo-relative path: in an e2e room
        it is a hash, which our own sends (or the requester's blob) explain."""
        path = str(data.get("file_path") or "")
        if self._conn.e2e_key is not None:
            blob = data.get("e2e")
            if isinstance(blob, str) and blob:
                self._conn.cipher.open_blob(blob)
            path = self._conn.cipher.names.get(path, path)
        return path

    def on_released(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        key = (self._conn.cipher.local_repo_id(str(data.get("repo_id") or "")), rel)
        queued = self.queued.pop(key, None)
        sessions = set(queued["sessions"]) if queued else set()
        reason = str(data.get("reason") or "")
        bounded_put(
            self._released, key, {"at": time.time(), "sessions": sessions, "reason": reason}, QUEUE_MEMORY
        )
        self._resolve(key, "released")
        place = f" (you were #{queued['position']} in line)" if queued and queued.get("position") else ""
        who = " (the room owner let you go first)" if reason == "owner" else ""
        print(f"hivelane: room {self._conn.room}: {rel} is free, your turn{place}{who}")

    def on_requested(self, data: dict[str, Any]) -> None:
        rel = self._frame_path(data)
        if not rel:
            return
        repo_id = self._conn.cipher.local_repo_id(str(data.get("repo_id") or ""))
        by = str(data.get("by") or "a teammate")
        agent = str(data.get("agent") or "unknown")
        session = self.last_editor.get((repo_id, rel))
        self._conn.add_session_note(
            session or f"*:{repo_id}",
            f"{by}'s agent is waiting for {rel}, finish up or hand it off",
        )
        print(f"hivelane: room {self._conn.room}: {by} ({agent}) is waiting for {rel}")

    # --- waiting ----------------------------------------------------------------

    async def wait_turn(self, rel: str, repo_id: str, timeout: float) -> None:
        """Wait until the relay releases a file we are in line for, at most
        `timeout`. Quieter than wait_for_file: being blocked already put us in
        line, and the holder is not told again by a file_request."""
        key = (repo_id, rel)
        released = self._released.get(key)
        if key not in self.queued or (released is not None and time.time() - released["at"] <= RELEASE_GRACE):
            return
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(key, []).append(future)
        try:
            await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            # Still taken: the edit check that follows gives the answer.
            pass
        finally:
            self._forget(key, future)

    def _forget(self, key: tuple[str, str], future: "asyncio.Future[str]") -> None:
        waiters = self._waiters.get(key)
        if waiters is not None and future in waiters:
            waiters.remove(future)
            if not waiters:
                del self._waiters[key]

    async def wait_for_file(self, rel: str, repo_id: str, timeout: float) -> dict[str, Any]:
        """One slice of `hivelane wait`: ask the relay for the file (it answers
        file_released when the file is, or becomes, ours to take) and wait up
        to timeout for that, or for one of our edit checks on it to pass.

        Every slice re-sends the file_request: the relay keeps our place and
        restarts its expiry, and a request lost to a reconnect is renewed."""
        key = (repo_id, rel)
        result: dict[str, Any] = {"file_path": rel, "room": self._conn.room}
        if not self._conn.live:
            # Fail open, like every hook: edits are not checked right now.
            return {**result, "free": True, "state": "offline"}
        released = self._released.get(key)
        if released is not None and time.time() - released["at"] <= RELEASE_GRACE:
            return {**result, "free": True, "state": "released"}
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(key, []).append(future)
        self._conn._send(FileRequest(file_path=rel, repo_id=repo_id))
        try:
            state = await asyncio.wait_for(asyncio.shield(future), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            queued = self.queued.get(key) or {}
            return {
                **result,
                "free": False,
                "state": "waiting",
                "queue_position": int(queued.get("position") or 0),
            }
        finally:
            self._forget(key, future)
        return {**result, "free": True, "state": state}
