"""Ways past a block: what lets a member edit a file others are holding.

* An owner releases a held edit or puts someone first (hold_release,
  queue_order): that member's edits pass everyone's touches for a while.
* A holder yields in a negotiation (server/negotiation.py): the asker passes
  that holder's touches, nobody else's.

Both run out by themselves. Blocks are remembered here too, so that an owner
can release one by its decision id. Bookkeeping only: no clock of its own, no
await; the edit decision reads it and Room moves the file's line to match.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

# Owner resolve actions (hold_release, queue_order). The member let through
# passes the other members' touches of that file for this long (or the block
# window, if longer): long enough for its agent to retry, short enough that
# the room is back to normal rules on its own.
OWNER_RELEASE_SECONDS = 60.0
# Blocks remembered for hold_release, oldest dropped first; and how long one
# can still be released (older ones have lapsed by themselves).
MAX_HELD_EDITS = 512
HOLD_RELEASABLE_SECONDS = 15 * 60.0


@dataclass
class HeldEdit:
    """A block an owner may release: who was held, on which file, and the
    e2e blob of the request (so the release can name the file in an
    encrypted room)."""

    user_id: str
    repo_id: str
    file_path: str
    timestamp: float
    e2e: str = ""


def _pass_until(now: float, block_window: float) -> float:
    return now + max(OWNER_RELEASE_SECONDS, block_window)


class Passes:
    """One room's held edits, go-firsts and yields."""

    def __init__(self) -> None:
        # Owner resolve actions: decision_id -> the block it recorded, and
        # (repo_id, file_path, user_id) -> until when that member's edits of
        # the file pass the other members' touches (see go_first).
        self._held: OrderedDict[str, HeldEdit] = OrderedDict()
        self._overrides: dict[tuple[str, str, str], float] = {}
        # Negotiation yields (server/negotiation.py): (repo_id, file_path,
        # asker) -> {holder: until when}; the holder's touches of the file
        # stop blocking the asker, nobody else's do.
        self._yields: dict[tuple[str, str, str], dict[str, float]] = {}

    def forget_member(self, user_id: str) -> None:
        """user_id left: whatever let its edits through is void."""
        for override in [k for k in self._overrides if k[2] == user_id]:
            del self._overrides[override]
        for key in [k for k in self._yields if k[2] == user_id]:
            del self._yields[key]

    # --- held edits ------------------------------------------------------------

    def record_hold(
        self,
        decision_id: str,
        user_id: str,
        repo_id: str,
        file_path: str,
        now: float,
        *,
        e2e: str = "",
    ) -> None:
        """Remember a block, so an owner can release it (hold_release)."""
        if not decision_id:
            return
        self._held[decision_id] = HeldEdit(user_id, repo_id, file_path, now, e2e)
        self._held.move_to_end(decision_id)
        while len(self._held) > MAX_HELD_EDITS:
            self._held.popitem(last=False)

    def held_edit(self, decision_id: str, now: float) -> Optional[HeldEdit]:
        """The block decision_id recorded, while it can still be released."""
        held = self._held.get(decision_id)
        if held is None:
            return None
        if now - held.timestamp > HOLD_RELEASABLE_SECONDS:
            del self._held[decision_id]
            return None
        return held

    # --- an owner's go-first ---------------------------------------------------

    def let_through(
        self, repo_id: str, file_path: str, user_id: str, now: float, block_window: float
    ) -> None:
        self._overrides[(repo_id, file_path, user_id)] = _pass_until(now, block_window)

    def withdraw(self, repo_id: str, file_path: str, user_id: str) -> None:
        self._overrides.pop((repo_id, file_path, user_id), None)

    def has_override(self, repo_id: str, file_path: str, user_id: str, now: float) -> bool:
        """True while an owner's go-first lets user_id's edits of the file
        through the other members' touches."""
        key = (repo_id, file_path, user_id)
        until = self._overrides.get(key)
        if until is None:
            return False
        if now > until:
            del self._overrides[key]
            return False
        return True

    # --- a holder's yield --------------------------------------------------------

    def yield_to(
        self,
        repo_id: str,
        file_path: str,
        holder: str,
        asker: str,
        now: float,
        block_window: float,
    ) -> None:
        until = _pass_until(now, block_window)
        self._yields.setdefault((repo_id, file_path, asker), {})[holder] = until

    def yielded_by(self, repo_id: str, file_path: str, user_id: str, now: float) -> set[str]:
        """The members who yielded file_path to user_id, and whose touches
        of it therefore no longer block user_id."""
        key = (repo_id, file_path, user_id)
        yields = self._yields.get(key)
        if not yields:
            return set()
        for holder in [h for h, until in yields.items() if now > until]:
            del yields[holder]
        if not yields:
            del self._yields[key]
            return set()
        return set(yields)
