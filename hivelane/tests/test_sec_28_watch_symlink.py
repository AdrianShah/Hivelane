"""`hivelane watch` / `run` never follow work-tree symlinks out of the repo
(hivelane/watch.py), and the daemon shares no edit content for a path that
resolves outside its repo (hivelane/daemon.py): a committed link such as
`notes.md -> ../outside/.env` must not carry the target's text to the room
under the link's in-repo name, past sensitive-file withholding."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from hivelane import watch
from hivelane.daemon import Daemon
from hivelane.events import NormalizedEvent
from hivelane.tests.test_daemon_batching import drain, flushed

ENV_NEW = "API_HOST=dummy-host.invalid\nSSH_NOTE=dummy-outside-note-alpha\n"
STATIC = "STATIC_HOST=dummy.invalid\nSTATIC_PASS=dummy_static_value_22222\n"


def layout(tmp_path: Path) -> tuple[Path, Path]:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("API_HOST=old.invalid\n", encoding="utf-8")
    (outside / "static.env").write_text(STATIC, encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8")
    os.symlink(os.path.join("..", "outside", ".env"), repo / "notes.md")
    os.symlink(outside / "static.env", repo / "static_ref.md")
    return repo.resolve(), outside


def test_watcher_never_reads_symlinks_out_of_the_repo(tmp_path: Path) -> None:
    repo, outside = layout(tmp_path)
    posted: list[dict] = []
    w = watch.Watcher(repo, posted.append, agent="aider")
    w.prime()
    assert all("dummy" not in (t or "") for t in w.snap.texts.values())

    (outside / ".env").write_text(ENV_NEW, encoding="utf-8")
    (repo / "static_ref.md").unlink()
    (repo / "app.py").write_text("a = 2\n", encoding="utf-8")
    events = w.poll()

    assert [Path(e["file_path"]).name for e in events] == ["app.py"]
    blob = repr(events) + repr(posted)
    assert "dummy-outside-note-alpha" not in blob
    assert "dummy_static_value_22222" not in blob


def test_daemon_shares_no_content_for_a_path_resolving_out_of_the_repo(tmp_path: Path) -> None:
    repo, outside = layout(tmp_path)
    (outside / ".env").write_text(ENV_NEW, encoding="utf-8")

    async def scenario() -> list[dict]:
        daemon = Daemon("TEAM42", "Ada", agent="aider", port=4698, batch_seconds=0.05, root=str(repo))
        for name, old, new in (
            ("notes.md", "API_HOST=old.invalid\n", ENV_NEW),
            ("static_ref.md", STATIC, ""),
            ("app.py", "a = 1\n", "a = 2\n"),
        ):
            await daemon.handle_event(
                NormalizedEvent(
                    kind="post_edit",
                    agent="aider",
                    session_id="s1",
                    cwd=str(repo),
                    file_path=str(repo / name),
                    old_content=old,
                    new_content=new,
                )
            )
        await flushed(daemon)
        return drain(daemon)

    messages = asyncio.run(scenario())
    blob = repr(messages)
    assert "app.py" in blob  # the real in-repo edit still goes out
    assert "dummy-outside-note-alpha" not in blob
    assert "dummy_static_value_22222" not in blob
    assert "notes.md" not in blob
