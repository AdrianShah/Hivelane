"""Ignore globs: the files a repo keeps out of coordination entirely.

Stdlib only, so the config loader can validate a `.hivelane.toml`'s globs
without importing the daemon. The globs come from committed project files a
fresh clone may carry, and they are matched on the daemon's event loop for
every hook event, so the matcher is a non-backtracking bit-parallel NFA
(time linear in the path length times the patterns' size, never exponential)
and the patterns themselves are bounded in number and length.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import cast

MAX_IGNORE_PATTERNS = 256
MAX_IGNORE_PATTERN_CHARS = 256

# Token kinds. A token is (kind, arg).
_LIT = 0  # arg: the character
_QMARK = 1  # one character other than "/"
_CLASS = 2  # arg: (negated, chars, ranges)
_STAR = 3  # any run of characters other than "/"
_GLOBSTAR = 4  # any run of characters
_GLOBSTAR_DIR = 5  # nothing, or any run of characters ending in "/"

_Class = tuple[bool, frozenset[str], tuple[tuple[str, str], ...]]
_Token = tuple[int, object]


def _parse_class(body: str) -> tuple[frozenset[str], tuple[tuple[str, str], ...]]:
    chars: set[str] = set()
    ranges: list[tuple[str, str]] = []
    i, n = 0, len(body)
    while i < n:
        if i + 2 < n and body[i + 1] == "-":
            lo, hi = body[i], body[i + 2]
            if lo > hi:
                raise ValueError(f"bad character range {lo}-{hi} in ignore glob")
            ranges.append((lo, hi))
            i += 3
        else:
            chars.add(body[i])
            i += 1
    return frozenset(chars), tuple(ranges)


def _tokenize(pattern: str) -> list[_Token]:
    tokens: list[_Token] = []

    def push(token: _Token) -> None:
        # Repeated wildcards of one kind mean the same as one.
        if token[0] >= _STAR and tokens and tokens[-1] == token:
            return
        tokens.append(token)

    i, n = 0, len(pattern)
    while i < n:
        char = pattern[i]
        if char == "*":
            if pattern.startswith("**", i):
                i += 2
                if pattern.startswith("/", i):
                    push((_GLOBSTAR_DIR, None))
                    i += 1
                else:
                    push((_GLOBSTAR, None))
                continue
            push((_STAR, None))
        elif char == "?":
            push((_QMARK, None))
        elif char == "[":
            end = i + 1
            if end < n and pattern[end] in "!^":
                end += 1
            if end < n and pattern[end] == "]":
                end += 1
            end = pattern.find("]", end)
            if end == -1:
                push((_LIT, char))
            else:
                body = pattern[i + 1 : end]
                negated = bool(body) and body[0] in "!^"
                if negated:
                    body = body[1:]
                chars, ranges = _parse_class(body)
                push((_CLASS, (negated, chars, ranges)))
                i = end + 1
                continue
        else:
            push((_LIT, char))
        i += 1
    return tokens


class IgnoreRules:
    """Files a repo keeps out of coordination entirely (generated code,
    lockfiles, vendored trees): no edit_check before them, no activity after.

    Matched against the repo-relative POSIX path with the gitignore flavour
    people already write globs in: `*` and `?` stay within one path segment,
    `**` spans any number of them (and `**/` also matches none), a pattern
    without a slash matches at any depth, and a pattern that matches a
    directory covers everything under it.

    Raises ValueError for more than MAX_IGNORE_PATTERNS patterns, a pattern
    longer than MAX_IGNORE_PATTERN_CHARS, or a malformed character class.
    """

    def __init__(self, patterns: Iterable[str] = ()) -> None:
        raw_patterns = list(patterns)
        if len(raw_patterns) > MAX_IGNORE_PATTERNS:
            raise ValueError(f"too many ignore globs (at most {MAX_IGNORE_PATTERNS})")
        kept: list[str] = []
        # Every pattern compiles into a run of NFA positions, one bit each, in
        # one integer; a set of active positions is a bit mask, so a step over
        # all patterns at once is a few integer operations (bit-parallel).
        self._literals: dict[str, int] = {}  # char -> positions consuming it
        self._qmarks = 0  # positions consuming any char but "/"
        self._classes: list[tuple[int, bool, frozenset[str], tuple[tuple[str, str], ...]]] = []
        self._dir_entries = 0  # `**/` entries: consume anything into "inside"
        self._dir_insides = 0  # `**/` insides: leave on "/"
        self._star_loops = 0  # stay on any char but "/"
        self._any_loops = 0  # stay on any char
        self._skip1 = 0  # match nothing: advance one position
        self._skip2 = 0  # match nothing: advance two positions
        self._accepts = 0
        start = 0
        bit = 0
        for raw in raw_patterns:
            if not isinstance(raw, str):
                raise ValueError("ignore globs must be strings")
            if len(raw) > MAX_IGNORE_PATTERN_CHARS:
                raise ValueError(f"ignore glob longer than {MAX_IGNORE_PATTERN_CHARS} characters")
            pattern = raw.strip().replace("\\", "/")
            if not pattern or pattern.startswith("#"):
                continue
            kept.append(raw.strip())
            anchored = "/" in pattern.rstrip("/")
            pattern = pattern.strip("/")
            if pattern.startswith("./"):
                pattern = pattern[2:]
            if not pattern:
                continue
            tokens = _tokenize(pattern)
            if not anchored and (not tokens or tokens[0] != (_GLOBSTAR_DIR, None)):
                tokens.insert(0, (_GLOBSTAR_DIR, None))
            start |= 1 << bit
            for kind, arg in tokens:
                mask = 1 << bit
                if kind == _LIT:
                    char = cast(str, arg)
                    self._literals[char] = self._literals.get(char, 0) | mask
                elif kind == _QMARK:
                    self._qmarks |= mask
                elif kind == _CLASS:
                    negated, chars, ranges = cast(_Class, arg)
                    self._classes.append((mask, negated, chars, ranges))
                elif kind == _STAR:
                    self._star_loops |= mask
                    self._skip1 |= mask
                elif kind == _GLOBSTAR:
                    self._any_loops |= mask
                    self._skip1 |= mask
                else:  # _GLOBSTAR_DIR: an entry position, then an inside one
                    self._dir_entries |= mask
                    self._skip2 |= mask
                    self._any_loops |= mask << 1
                    self._dir_insides |= mask << 1
                    bit += 1
                bit += 1
            self._accepts |= 1 << bit
            bit += 1
        self.patterns: tuple[str, ...] = tuple(kept)
        self._start = self._close(start)
        self._advance: dict[str, int] = {}

    def __bool__(self) -> bool:
        return bool(self._accepts)

    def _close(self, states: int) -> int:
        """`states` plus every position reachable without consuming a char."""
        while True:
            grown = states | ((states & self._skip1) << 1) | ((states & self._skip2) << 2)
            if grown == states:
                return states
            states = grown

    def _advancing(self, char: str) -> int:
        """Positions that consume `char` and move on by one."""
        mask = self._advance.get(char)
        if mask is None:
            mask = self._literals.get(char, 0) | self._dir_entries
            if char != "/":
                mask |= self._qmarks
            else:
                mask |= self._dir_insides
            for bit, negated, chars, ranges in self._classes:
                hit = char in chars or any(lo <= char <= hi for lo, hi in ranges)
                if hit is not negated:
                    mask |= bit
            if len(self._advance) < 1024:
                self._advance[char] = mask
        return mask

    def matches(self, rel: str) -> bool:
        if not self._accepts:
            return False
        path = rel.replace("\\", "/")
        # One pass over the path: the file itself matches at the end, and each
        # directory above it just before the "/" that follows it.
        states = self._start
        for char in path:
            if char == "/":
                if states & self._accepts:
                    return True
                loops = self._any_loops
                jump = (states & self._dir_entries) << 2  # `**/` entry on "/"
            else:
                loops = self._any_loops | self._star_loops
                jump = 0
            states = self._close(((states & self._advancing(char)) << 1) | jump | (states & loops))
            if not states:
                return False
        return bool(states & self._accepts)
