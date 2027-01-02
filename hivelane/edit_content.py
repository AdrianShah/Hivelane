"""What is said about an edit: which definitions and lines it touches, and its
diff, redacted and cut to what a message may carry.

Functions of a file's old and new text, with no knowledge of rooms or
connections. All of it is CPU work: on a big file the caller runs it in a
worker thread.
"""

from __future__ import annotations

import difflib
from typing import Optional, Sequence

from hivelane import redact, symbols
from hivelane.depgraph import DepTracker

# One file's diff (the relay keeps 64 KB, server/config.py); longer ones are
# truncated, with TRUNCATED_MARKER appended.
MAX_DIFF_BYTES = 60 * 1024

# Above this, old+new content is not diffed at all (difflib is roughly
# quadratic): the change goes out path-only, still detected as an overlap.
MAX_DIFF_INPUT_BYTES = 512 * 1024
TRUNCATED_MARKER = chr(10) + "[... truncated by hivelane]"

# Mirrors server/decision.py _ALWAYS_WARN_BASENAMES: files the relay always judges
# at file level. In an e2e room it only sees a hashed path and cannot tell, so
# the daemon sends such a file's edits with no symbols or line ranges, which
# makes the relay's decision file-level for it too.
_ALWAYS_WARN_BASENAMES = (
    "package.json",
    "pyproject.toml",
    "requirements*.txt",
    "*.lock",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "bun.lockb",
    "go.sum",
    "go.mod",
    "Cargo.toml",
    "tsconfig*.json",
    ".env*",
    "Dockerfile",
    ".hivelane.toml",
)


def placed_symbols(names: Sequence[str]) -> list[str]:
    """`names` without "<module>", for an e2e room's relay: it cannot read the
    hashed name, so it would take all top-level code for one function. Without
    it the relay compares line ranges, as it does itself in a plain room."""
    return [name for name in names if name != "<module>"]


def is_always_warn_file(file_path: str) -> bool:
    import fnmatch

    parts = file_path.replace("\\", "/").split("/")
    basename = parts[-1]
    if any(fnmatch.fnmatchcase(basename, pattern) for pattern in _ALWAYS_WARN_BASENAMES):
        return True
    return ".github" in parts[:-1] and basename.endswith((".yml", ".yaml"))


def unified_diff(file_path: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{file_path}",
        tofile=f"b/{file_path}",
        n=2,
    )
    return "".join(lines).strip()


def truncate_utf8(text: str, limit: int, marker: str = TRUNCATED_MARKER) -> str:
    """text cut to at most limit UTF-8 bytes (marker included), on a
    character boundary; unchanged when it already fits."""
    if limit <= 0 or len(text) * 4 <= limit:
        return text
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text
    room = max(0, limit - len(marker.encode("utf-8")))
    return data[:room].decode("utf-8", "ignore") + marker


def clean_text(text: Optional[str]) -> Optional[str]:
    """text with lone surrogates (a JS agent's half-cut emoji) replaced, so it
    can be encoded: one unencodable prompt must not poison every later send."""
    if not text:
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return text


def capped_diff(file_path: str, old: str, new: str, redactor: Optional[redact.Redactor] = None) -> str:
    """unified_diff, redacted, then truncated to MAX_DIFF_BYTES; skipped ("")
    above MAX_DIFF_INPUT_BYTES of input. Redaction runs before the cut, so a
    secret straddling it cannot slip past half-matched. Blocking."""
    if len(old) + len(new) > MAX_DIFF_INPUT_BYTES:
        return ""
    diff = unified_diff(file_path, old, new)
    if diff and redactor is not None:
        # Secrets out, and a sensitive file's diff withheld entirely; the
        # path still goes, so overlaps on it are still detected.
        diff = redactor.diff(file_path, diff)
    return truncate_utf8(diff, MAX_DIFF_BYTES)


def post_edit_work(
    rel: str,
    old: str,
    new: str,
    known_old: bool,
    share_diffs: bool,
    redactor: redact.Redactor,
    deps: DepTracker,
    repo_id: str,
) -> tuple[list[str], list[tuple[int, int]], str]:
    """(symbols, line ranges, diff) of a finished edit. Without a known old
    version every line would count as changed, which says nothing, so no
    symbols are sent; without share_diffs the content stays here (the path
    still goes out, so overlaps are still detected)."""
    names: list[str] = []
    ranges: list[tuple[int, int]] = []
    if known_old:
        names, ranges = change_symbols(rel, old, new)
        deps.record_local(rel, old, new, repo_id)
    diff = capped_diff(rel, old, new, redactor) if share_diffs else ""
    return names, ranges, diff


def edit_symbols(
    rel: str, old: Optional[str], hints: Optional[list[dict[str, str]]]
) -> tuple[list[str], list[tuple[int, int]]]:
    """Symbols and line ranges a pending edit is predicted to touch, from its
    old/new string hints against the file's current content."""
    if not old or not hints or len(old) > symbols.MAX_SOURCE_BYTES:
        return [], []
    written = next((h["write"] for h in hints if isinstance(h.get("write"), str)), None)
    if written is not None:
        return write_symbols(rel, old, written)
    ranges: list[tuple[int, int]] = []
    for hint in hints:
        ranges.extend(symbols.predict_ranges(old, hint.get("old") or ""))
    ranges = symbols.merge_ranges(ranges)
    if not ranges:
        return [], []
    return symbols.symbols_for_ranges(rel, old, ranges), ranges


def write_symbols(rel: str, old: str, new: str) -> tuple[list[str], list[tuple[int, int]]]:
    """What a whole-file write is about to change: the definitions whose
    lines it edits or removes (named in the current file) and the ones it
    adds (named in the new content). A pure insertion claims no existing
    definition; its insertion point still goes into the line ranges, which
    are in the current file's numbering like every other pre-edit
    prediction."""
    if len(new) > symbols.MAX_SOURCE_BYTES or old == new:
        return [], []
    a, b = symbols.source_lines(old), symbols.source_lines(new)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=len(a) + len(b) > 4000)
    changed_old: list[tuple[int, int]] = []
    anchors: list[tuple[int, int]] = []
    added_new: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if i2 > i1:  # replace / delete: existing lines change
            changed_old.append((i1 + 1, i2))
        else:  # insert: between old lines i1 and i1 + 1
            line = max(1, min(i1, len(a)) or 1)
            anchors.append((line, line))
        if j2 > j1:
            added_new.append((j1 + 1, j2))
    names = symbols.symbols_for_ranges(rel, old, symbols.merge_ranges(changed_old))
    for name in symbols.symbols_for_ranges(rel, new, symbols.merge_ranges(added_new)):
        if name not in names:
            names.append(name)
    ranges = symbols.merge_ranges(changed_old + anchors)
    return names[: symbols.MAX_SYMBOLS], ranges[:200]


def change_symbols(rel: str, old: str, new: str) -> tuple[list[str], list[tuple[int, int]]]:
    """Symbols and new-file line ranges a finished edit changed."""
    if max(len(old), len(new)) > symbols.MAX_SOURCE_BYTES:
        return [], []
    ranges = symbols.changed_line_ranges(old, new)
    if not ranges:
        return [], []
    return symbols.symbols_for_ranges(rel, new, ranges), ranges[:200]
