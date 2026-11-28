"""Git evidence for outcome labels (hivelane/outcomes.py), gathered cheaply.

Two probes, both run by the daemon off the hook path (a worker thread), and
only for repos that have warn/block records still inside the horizon:

* **Conflicts in progress.** While MERGE_HEAD, CHERRY_PICK_HEAD, REVERT_HEAD,
  REBASE_HEAD, rebase-merge/ or rebase-apply/ exists, the unmerged paths
  (`git diff --name-only --diff-filter=U`) plus the "# Conflicts:" list git
  writes into MERGE_MSG. The second catches a conflict already resolved
  and staged by the time we look (a resolution commit's pre-commit hook).
  Only stat() calls when nothing is in progress.
* **Integrations.** New entries in the HEAD reflog (a file read from a saved
  offset, no subprocess when nothing changed) that bring upstream work in: a
  merge, a pull, the start of a rebase. For each, the files the other side
  changed (`git diff --name-only <merge-base> <new>`), and for files with a
  record, the definitions those changes touch (`git diff -U0`, the same
  symbol extraction the daemon uses for edits).

Anything that fails (no git, a timeout, a shallow clone) yields no evidence:
fail open, label later or never.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Iterable, Optional

from hivelane import gitinfo
from hivelane.outcomes import DecisionRecord, Evidence, RepoOutcomes
from hivelane.pending import parse_diff_ranges, run_git

Runner = Callable[..., Optional[str]]

IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-merge", "rebase-apply")
# Reflog bytes read per probe: a huge first read (an old repo) is skipped to
# its tail rather than parsed whole.
MAX_REFLOG_READ = 256 * 1024
MAX_INTEGRATIONS = 20
MAX_SYMBOL_FILES = 30
MAX_SOURCE_BYTES = 1024 * 1024
_ZERO = "0" * 40

_REFLOG_RE = re.compile(r"^([0-9a-f]{40,64}) ([0-9a-f]{40,64}) .*? (\d+) [+-]\d{4}\t(.*)$")


def in_progress(gdir: Path) -> str:
    """Which conflict-capable operation is in progress ("" when none)."""
    for name in IN_PROGRESS:
        try:
            if (gdir / name).exists():
                return name
        except OSError:
            continue
    return ""


def merge_msg_conflicts(text: str) -> list[str]:
    """Paths under the "# Conflicts:" header git writes into MERGE_MSG."""
    paths: list[str] = []
    active = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in ("# Conflicts:", "Conflicts:"):
            active = True
            continue
        if not active:
            continue
        if line.startswith("#\t") or line.startswith("\t"):
            path = line.lstrip("#").strip()
            if path:
                paths.append(path)
        elif stripped == "#":
            continue
        else:
            active = False
    return paths


def conflicted_paths(root: Path, gdir: Path, git: Runner = run_git) -> list[str]:
    out = git(root, "diff", "--name-only", "--diff-filter=U") or ""
    paths = [line.strip() for line in out.splitlines() if line.strip()]
    try:
        paths += merge_msg_conflicts((gdir / "MERGE_MSG").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        # No MERGE_MSG (no merge in progress): git diff's list is all there is.
        pass
    return list(dict.fromkeys(paths))


def is_integration(message: str) -> bool:
    """A reflog message for an operation that brings someone else's work in."""
    head = message.split(":", 1)[0]
    if message.startswith("merge "):
        return True
    if head.startswith(("pull", "rebase")) and "(start)" in head:
        return True
    return head.startswith("pull") and "(" not in head


def parse_reflog(text: str) -> list[tuple[str, str, float, str]]:
    """(old, new, unix time, message) for each well-formed reflog line."""
    out = []
    for line in text.splitlines():
        match = _REFLOG_RE.match(line)
        if match:
            out.append((match.group(1), match.group(2), float(match.group(3)), match.group(4)))
    return out


def read_reflog(gdir: Path, offset: int) -> tuple[str, int]:
    """New reflog text since offset, and the new offset. A shrunk file (gc,
    reflog expire) is reread from the start; entry times filter repeats."""
    path = gdir / "logs" / "HEAD"
    try:
        size = path.stat().st_size
    except OSError:
        return "", offset
    if size < offset:
        offset = 0
    if size == offset:
        return "", offset
    start = max(offset, size - MAX_REFLOG_READ)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            data = handle.read(size - start)
    except OSError:
        return "", offset
    skip = 0
    if start > offset:
        # Jumped into the middle of a line: drop it.
        skip = data.find(b"\n") + 1
        if skip == 0:
            return "", offset
    # Only whole lines: a line being appended right now is read next time.
    last = data.rfind(b"\n")
    if last < skip:
        return "", start + skip if start > offset else offset
    return data[skip : last + 1].decode("utf-8", "replace"), start + last + 1


def landed_symbols(root: Path, base: str, new: str, rel: str, git: Runner = run_git) -> Optional[list[str]]:
    """Definitions in rel that base..new changed, or None when unknown."""
    from hivelane import symbols

    diff = git(root, "diff", "-U0", "--no-color", "--no-ext-diff", base, new, "--", rel)
    if diff is None:
        return None
    ranges = parse_diff_ranges(diff).get(rel)
    if not ranges:
        return None
    source = git(root, "show", f"{new}:{rel}")
    if source is None or len(source) > MAX_SOURCE_BYTES:
        return None
    names = symbols.symbols_for_ranges(rel, source, ranges)
    return names or None


def probe(
    root: Path,
    repo: RepoOutcomes,
    now: float,
    git: Runner = run_git,
    gdir: Optional[Path] = None,
) -> list[tuple[DecisionRecord, Evidence]]:
    """New evidence for repo's open records. Updates repo's cursors (and
    marks it dirty when they move)."""
    found: list[tuple[DecisionRecord, Evidence]] = []
    gdir = gdir or gitinfo.git_dir(root)
    if gdir is None:
        return found
    open_records = repo.open_records(now)
    by_path: dict[str, list[DecisionRecord]] = {}
    for record in open_records:
        by_path.setdefault(record.rel, []).append(record)

    # 1. A conflict in progress.
    op = in_progress(gdir)
    if op:
        if repo.conflict_op != op:
            repo.conflict_op, repo.conflict_seen = op, []
            repo.dirty = True
        if by_path:
            for path in conflicted_paths(root, gdir, git):
                if path in repo.conflict_seen:
                    continue
                repo.conflict_seen.append(path)
                repo.dirty = True
                for record in by_path.get(path, []):
                    if record.t <= now:
                        found.append((record, Evidence("merge_conflict", now, op=f"{op}:{path}:{int(now)}")))
    elif repo.conflict_op:
        repo.conflict_op, repo.conflict_seen = "", []
        repo.dirty = True

    # 2. Integrations since the last probe.
    text, offset = read_reflog(gdir, repo.reflog_offset)
    if offset != repo.reflog_offset:
        repo.reflog_offset = offset
        repo.dirty = True
    if not text:
        return found
    # >=: reflog times are whole seconds; a repeat (a reread after gc) is
    # deduplicated by its evidence op key.
    entries = [e for e in parse_reflog(text) if e[2] >= repo.reflog_seen]
    if entries:
        repo.reflog_seen = max(e[2] for e in entries)
        repo.dirty = True
    if not by_path:
        return found
    integrations = [e for e in entries if is_integration(e[3]) and e[0] != _ZERO and e[0] != e[1]]
    symbol_budget = MAX_SYMBOL_FILES
    for old, new, when, _message in integrations[-MAX_INTEGRATIONS:]:
        # Reflog times are whole seconds: allow the one being truncated.
        relevant = [r for r in open_records if r.t <= when + 1]
        if not relevant:
            continue
        base = (git(root, "merge-base", old, new) or "").strip() or old
        changed = git(root, "diff", "--name-only", "--no-renames", base, new)
        if changed is None:
            continue
        touched = {line.strip() for line in changed.splitlines() if line.strip()}
        for rel in sorted(touched & {r.rel for r in relevant}):
            names: Optional[list[str]] = None
            if symbol_budget > 0:
                symbol_budget -= 1
                names = landed_symbols(root, base, new, rel, git)
            for record in by_path.get(rel, []):
                if record.t <= when + 1:
                    found.append((record, Evidence("landed", when, symbols=names, op=f"{new[:12]}:{rel}")))
    return found


def attach(found: Iterable[tuple[DecisionRecord, Evidence]]) -> int:
    from hivelane.outcomes import add_evidence

    return sum(1 for record, evidence in found if add_evidence(record, evidence))
