"""End-to-end encryption, as one connection does it: what the relay of an
encrypted room gets to see.

Every message is sealed before it is framed. Names become keyed hashes, so the
relay can still match overlaps (equal names hash equal), and everything
readable goes into a blob only the team's key opens. What comes back is opened
the same way. RoomCipher remembers which name each hash stands for, so answers
that quote a hash can be read out in real names.

hivelane/crypto.py has the primitives. Two kinds of message are sealed by the
modules that define them, with this one's hashes: negotiation requests
(hivelane/negotiate.py) and the brief (hivelane/brief.py).
"""

from __future__ import annotations

import hashlib
import re
import sys
from collections import OrderedDict
from typing import Any, Collection, Optional

from hivelane import areas, crypto, symbols
from hivelane.edit_content import is_always_warn_file, placed_symbols
from hivelane.protocol import (
    E2E_MAX_CHARS,
    ActivityMessage,
    EditCheckRequest,
    EditCheckResponse,
    FileChange,
    FileRequest,
    IntentMessage,
    PeerTouch,
    PendingChanges,
    PendingFile,
    PlanConflicts,
    PlanMessage,
    Task,
    TaskRequest,
)

# h:-token -> real name memory for an e2e room (own sends, teammates' blobs).
E2E_NAME_CACHE_SIZE = 4096
# Headroom under the relay's blob limit for JSON and base64 overhead.
# v2 seal pads the plaintext (powers of two to 16 KiB, then 16 KiB steps),
# adding up to 16 KiB before base64 (~21.8 K characters).
E2E_BLOB_BUDGET = E2E_MAX_CHARS - 24 * 1024
# Diffs inside an envelope that would not fit are cut to this many characters.
E2E_DIFF_FALLBACK_CHARS = 4000
# Repo tokens remembered (_repo_tokens): the repos in one room, with room to spare.
REPO_TOKEN_CACHE_SIZE = 64
_HASH_TOKEN = re.compile(r"h:[0-9a-f]{32}")


class RoomCipher:
    """Seals and opens for one connection. Without a key (a room that is not
    encrypted) names and text pass through as they are."""

    def __init__(self, room: str, self_ids: Collection[str], key: Optional[crypto.RoomKey]) -> None:
        self._room = room
        # The names our own events come back under: those are never opened.
        self._self_ids = self_ids
        self.key = key
        # h:-token -> the name it hashes, learned from our own sends and from
        # teammates' decrypted blobs, so relay reasons read in real names.
        self.names: OrderedDict[str, str] = OrderedDict()
        # Repo tokens we sent -> our repo_id (wire_repo_id).
        self._repo_tokens: dict[str, str] = {}
        # user_id -> that teammate's latest decrypted task (intent or plan).
        self._peer_tasks: dict[str, str] = {}

    # --- names ----------------------------------------------------------------

    def hash(self, value: str) -> str:
        """value's h:-token (remembered, to turn relay reasons back into names)."""
        key = self.key
        if key is None or not value or value == symbols.IMPORTS:
            return value
        token = key.hash(value)
        self._remember_name(token, value)
        return token

    def content_version(self, content: str) -> str:
        """A fingerprint of one version of a file, sent with line numbers so
        the relay compares them only within one version. Keyed in an e2e room
        (the relay must not be able to confirm a guessed file content)."""
        key = self.key
        if key is not None:
            return key.hash(content)
        return hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()[:32]

    def _remember_name(self, token: str, value: str) -> None:
        self.names.pop(token, None)
        self.names[token] = value
        while len(self.names) > E2E_NAME_CACHE_SIZE:
            self.names.popitem(last=False)

    def wire_repo_id(self, repo_id: str) -> str:
        """repo_id as sent: in an e2e room a keyed token (equality kept, so
        clones still group; a guessed origin URL can no longer be confirmed)."""
        key = self.key
        token_of = getattr(key, "repo_token", None)
        if key is None or not repo_id or token_of is None:
            return repo_id
        token = token_of(repo_id)
        self._repo_tokens[token] = repo_id
        while len(self._repo_tokens) > REPO_TOKEN_CACHE_SIZE:
            self._repo_tokens.pop(next(iter(self._repo_tokens)))
        return token

    def local_repo_id(self, wire: str) -> str:
        """A repo_id from the relay as our own id, when it is one of our tokens."""
        return self._repo_tokens.get(wire, wire)

    def reveal(self, text: Optional[str]) -> Optional[str]:
        """text with every h:-token we know replaced by its real name."""
        if not text or self.key is None or "h:" not in text:
            return text
        return _HASH_TOKEN.sub(lambda m: self.names.get(m.group(0), m.group(0)), text)

    def _learn(self, envelope: dict[str, Any]) -> None:
        """Remember the hashes of every name in a decrypted envelope."""
        key = self.key
        if key is None:
            return

        def listed(value: Any) -> list[Any]:
            return value if isinstance(value, list) else []

        names: list[Any] = []
        for change in listed(envelope.get("changes")):
            if isinstance(change, dict):
                names.append(change.get("file_path"))
                names.extend(listed(change.get("symbols")))
        names.append(envelope.get("file_path"))
        names.extend(listed(envelope.get("files")))
        names.extend(listed(envelope.get("areas")))
        names.extend(listed(envelope.get("symbols")))
        names.append(envelope.get("branch"))
        for name in names:
            if isinstance(name, str) and name and name != symbols.IMPORTS:
                self._remember_name(key.hash(name), name)

    # --- sealing --------------------------------------------------------------

    def seal(
        self,
        message: ActivityMessage
        | IntentMessage
        | EditCheckRequest
        | PlanMessage
        | FileRequest
        | TaskRequest
        | PendingChanges,
    ) -> Any:
        """The e2e form of message: names hashed, content emptied, the real
        values in its blob. The relay still matches overlaps (equal names hash
        equal) but can read nothing."""
        key = self.key
        assert key is not None
        if isinstance(message, PendingChanges):
            # Paths and symbols hashed like an edit_check's, so the relay can
            # match them; the real ones (for dashboards) only in the blob.
            blob = key.seal(
                "pending",
                {
                    "v": 1,
                    "files": [{"path": f.path, "symbols": list(f.symbols)} for f in message.files],
                    "branch": message.branch,
                    "base": message.base,
                },
            )
            # Config files go without symbols or lines: the relay cannot read
            # their names to judge them whole, so it gets nothing finer.
            files = [
                PendingFile(
                    path=self.hash(f.path),
                    symbols=[] if is_always_warn_file(f.path) else [self.hash(s) for s in f.symbols],
                    since=f.since,
                    line_ranges=[] if is_always_warn_file(f.path) else list(f.line_ranges),
                )
                for f in message.files
            ]
            return message.model_copy(
                update={
                    "files": files,
                    "branch": self.hash(message.branch),
                    "base": self.hash(message.base),
                    "base_rev": self.hash(message.base_rev),
                    "e2e": blob,
                    "repo_id": self.wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, FileRequest):
            # An edit_check-shaped envelope: the relay copies it onto the
            # file_requested a holder gets, whose daemon opens it like any
            # edit_check blob (no new envelope type for dashboards to learn).
            rel = message.file_path
            blob = key.seal("edit_check", {"v": 1, "file_path": rel, "symbols": [], "branch": ""})
            return message.model_copy(
                update={"file_path": self.hash(rel), "e2e": blob, "repo_id": self.wire_repo_id(message.repo_id)}
            )
        if isinstance(message, TaskRequest):
            # Title, body and note text only in the blob; files hashed so the
            # relay can still match reservations against edit_checks.
            content = (
                message.title
                or message.body
                or message.text
                or message.files
                or message.areas
                or message.check
                or message.branch
                or message.commit
            )
            blob = (
                key.seal(
                    "task",
                    {
                        "v": 1,
                        "title": message.title,
                        "body": message.body,
                        "text": message.text,
                        "files": list(message.files),
                        "areas": list(message.areas),
                        "check": message.check,
                        "branch": message.branch,
                        "commit": message.commit,
                    },
                )
                if content
                else ""
            )
            return message.model_copy(
                update={
                    "title": "",
                    "body": "",
                    "text": "",
                    "check": "",
                    "files": [self.hash(f) for f in message.files],
                    "areas": [self.hash(a) for a in message.areas],
                    "branch": self.hash(message.branch) if message.branch else "",
                    "commit": self.hash(message.commit) if message.commit else "",
                    "e2e": blob,
                    "repo_id": self.wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, IntentMessage):
            blob = key.seal("intent", {"v": 1, "prompt": message.prompt})
            return message.model_copy(update={"prompt": "", "e2e": blob, "repo_id": self.wire_repo_id(message.repo_id)})
        if isinstance(message, EditCheckRequest):
            rel = message.file_path
            names, ranges = list(message.symbols), list(message.line_ranges)
            blob = key.seal(
                "edit_check",
                {"v": 1, "file_path": rel, "symbols": names, "branch": message.branch},
            )
            if is_always_warn_file(rel):
                # The relay cannot see this is a manifest/lockfile: give it
                # nothing finer than the file to judge by.
                names, ranges = [], []
            elif ranges:
                names = placed_symbols(names)
            return message.model_copy(
                update={
                    "file_path": self.hash(rel),
                    "symbol": None,
                    "symbols": [self.hash(s) for s in names],
                    "line_ranges": ranges,
                    "area_hashes": [self.hash(area) for area in areas.parent_dirs(rel)],
                    "branch": self.hash(message.branch),
                    "e2e": blob,
                    "repo_id": self.wire_repo_id(message.repo_id),
                }
            )
        if isinstance(message, PlanMessage):
            blob = key.seal(
                "plan",
                {
                    "v": 1,
                    "summary": message.summary,
                    "files": list(message.files),
                    "symbols": list(message.symbols),
                    "branch": message.branch,
                },
            )
            return message.model_copy(
                update={
                    "summary": "",
                    "files": [self.hash(f) for f in message.files],
                    "symbols": [self.hash(s) for s in message.symbols],
                    "branch": self.hash(message.branch),
                    "e2e": blob,
                    "repo_id": self.wire_repo_id(message.repo_id),
                }
            )
        # ActivityMessage
        blob = _seal_activity(key, message)
        changes = []
        for change in message.changes:
            warn_only = is_always_warn_file(change.file_path)
            changes.append(
                FileChange(
                    file_path=self.hash(change.file_path),
                    diff="",
                    symbols=[]
                    if warn_only
                    else [
                        self.hash(s) for s in (placed_symbols(change.symbols) if change.line_ranges else change.symbols)
                    ],
                    line_ranges=[] if warn_only else list(change.line_ranges),
                    version=change.version,
                )
            )
        return message.model_copy(
            update={
                "prompt": None,
                "changes": changes,
                "branch": self.hash(message.branch),
                "base_commit": self.hash(message.base_commit),
                "e2e": blob,
                "repo_id": self.wire_repo_id(message.repo_id),
            }
        )

    # --- opening --------------------------------------------------------------

    def open_blob(self, blob: str) -> Optional[tuple[str, dict[str, Any]]]:
        """(type, envelope) of a teammate's blob, learning its names; None when
        there is no key or it does not open (a teammate with the wrong key)."""
        if not blob or self.key is None:
            return None
        try:
            opened = self.key.open(blob)
        except (crypto.DecryptError, crypto.E2EUnavailable) as exc:
            print(f"hivelane: room {self._room}: cannot decrypt a teammate's message ({exc})", file=sys.stderr)
            return None
        self._learn(opened[1])
        return opened

    def _open_peer(self, peer: PeerTouch) -> PeerTouch:
        """A relay PeerTouch with the teammate's real task, symbols and branch."""
        opened = self.open_blob(peer.e2e)
        envelope = opened[1] if opened else {}
        task = envelope.get("prompt") or envelope.get("summary") or self._peer_tasks.get(peer.user_id)
        update: dict[str, Any] = {
            "symbols": [self.names.get(s, s) for s in peer.symbols],
            "branch": self.names.get(peer.branch, peer.branch),
            # Opened: the agent's ack needs none of it, and a few teammates'
            # blobs could otherwise push the ack past the hook's size cap.
            "e2e": "",
        }
        if task and not peer.prompt:
            update["prompt"] = str(task)
        return peer.model_copy(update=update)

    def open_response(self, response: EditCheckResponse, rel: str) -> EditCheckResponse:
        others = [self._open_peer(peer) for peer in response.others]
        return response.model_copy(
            update={
                "file_path": rel,
                "others": others,
                "reason": self.reveal(response.reason) or "",
                "suggestion": self.reveal(response.suggestion) or "",
            }
        )

    def open_plan_conflicts(self, conflicts: PlanConflicts) -> PlanConflicts:
        opened = []
        for conflict in conflicts.conflicts:
            found = self.open_blob(conflict.e2e)
            envelope = found[1] if found else {}
            summary = envelope.get("summary") or envelope.get("prompt") or conflict.summary
            opened.append(
                conflict.model_copy(
                    update={
                        "file_path": self.names.get(conflict.file_path, conflict.file_path),
                        "summary": str(summary or ""),
                    }
                )
            )
        return conflicts.model_copy(update={"conflicts": opened})

    def open_feed_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """A feed event (dict) with a teammate's blob opened: real paths and
        diffs for depgraph, and their latest task remembered.

        In an e2e room a teammate's changes and prompt are taken only from a
        blob that opens under the room key. Cleartext ones (no blob, or one
        that does not open) could be the relay's own, so they are dropped
        before depgraph and ghost merge see them."""
        if self.key is None:
            return event
        user_id = event.get("user_id")
        if isinstance(user_id, str) and user_id in self._self_ids:
            return event
        blob = event.get("e2e")
        opened = self.open_blob(blob) if isinstance(blob, str) and blob else None
        if opened is None:
            return self._without_cleartext_content(event)
        kind, envelope = opened
        task = envelope.get("prompt") or envelope.get("summary")
        if isinstance(user_id, str) and isinstance(task, str) and task:
            self._peer_tasks[user_id] = task[:500]
            while len(self._peer_tasks) > 256:
                self._peer_tasks.pop(next(iter(self._peer_tasks)))
        if kind == "activity" and isinstance(envelope.get("changes"), list):
            opened_event = {**event, "changes": envelope["changes"], "prompt": envelope.get("prompt")}
            for key in ("branch", "base_commit"):
                if isinstance(envelope.get(key), str):
                    opened_event[key] = envelope[key]
            return opened_event
        return self._without_cleartext_content(event)

    @staticmethod
    def _without_cleartext_content(event: dict[str, Any]) -> dict[str, Any]:
        """event without the changes and prompt an e2e room's relay could
        have written (the blob, which it cannot forge, did not supply them)."""
        if "changes" not in event and "prompt" not in event:
            return event
        return {**event, "changes": [], "prompt": None}

    def open_task(self, task: Task) -> Task:
        """task readable: in an e2e room its title, body, files and note text
        come out of their blobs (hashes we cannot open stay as they are)."""
        if self.key is None:
            return task
        update: dict[str, Any] = {"repo_id": self._repo_tokens.get(task.repo_id, task.repo_id)}
        opened = self.open_blob(task.e2e) if task.e2e else None
        if opened is not None:
            envelope = opened[1]
            update["title"] = str(envelope.get("title") or "")
            update["body"] = str(envelope.get("body") or "")
            update["check"] = str(envelope.get("check") or "")
            for area in envelope.get("areas") or []:
                self.hash(str(area))  # remembered, so the hashes below open
        else:
            # Members seal their tasks here, so readable text did not come from
            # one: neither a person nor autopilot may take it for a teammate's.
            update.update(title="", body="", check="")
        update["files"] = [self.names.get(f, f) for f in task.files]
        update["areas"] = [self.names.get(a, a) for a in task.areas]
        notes = []
        for note in task.notes:
            opened_note = self.open_blob(note.e2e) if note.e2e else None
            text = str(opened_note[1].get("text") or "") if opened_note is not None else note.text
            notes.append(note.model_copy(update={"text": text, "e2e": ""}))
            for name in ("branch", "commit"):
                if opened_note is not None and opened_note[1].get(name):
                    self.hash(str(opened_note[1][name]))
        update["notes"] = notes
        update["branch"] = self.names.get(task.branch, task.branch)
        update["commit"] = self.names.get(task.commit, task.commit)
        update["e2e"] = ""
        return task.model_copy(update=update)


def _seal_activity(key: crypto.RoomKey, message: ActivityMessage) -> str:
    """The activity blob, cut down until it fits the relay's blob limit:
    whole diffs, then truncated ones, then paths and symbols alone."""

    def envelope(limit: Optional[int], prompt: Optional[str]) -> dict[str, Any]:
        return {
            "v": 1,
            "prompt": prompt,
            "branch": message.branch,
            "base_commit": message.base_commit,
            "changes": [
                {
                    "file_path": change.file_path,
                    "diff": change.diff if limit is None else change.diff[:limit],
                    "symbols": list(change.symbols),
                }
                for change in message.changes
            ],
        }

    blob = ""
    for limit, prompt in (
        (None, message.prompt),
        (E2E_DIFF_FALLBACK_CHARS, message.prompt),
        (0, (message.prompt or "")[:500] or None),
    ):
        blob = key.seal("activity", envelope(limit, prompt))
        if len(blob) <= E2E_BLOB_BUDGET:
            return blob
    # Still over (a great many files or symbols): paths alone. Never a blob
    # past the relay's limit, which would drop the whole activity.
    bare = {
        "v": 1,
        "prompt": None,
        "branch": message.branch,
        "base_commit": message.base_commit,
        "changes": [{"file_path": c.file_path, "diff": "", "symbols": []} for c in message.changes],
    }
    blob = key.seal("activity", bare)
    return blob if len(blob) <= E2E_BLOB_BUDGET else ""
