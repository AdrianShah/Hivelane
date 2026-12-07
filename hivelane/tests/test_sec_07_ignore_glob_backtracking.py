"""Ignore globs from a committed .hivelane.toml cannot stall the daemon:
matching never backtracks, the globs are bounded, and malformed ones are a
config error rather than an uncaught exception."""

from __future__ import annotations

import signal
import time
from pathlib import Path

import pytest

from hivelane import config as cfg
from hivelane.daemon import IgnoreRules

PATH = "src/components/settings/panel.tsx"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cfg.HOME_ENV, str(tmp_path / "home"))


def _bounded(seconds: float, fn, *args):  # type: ignore[no-untyped-def]
    """Run fn, failing instead of hanging if it takes longer than `seconds`."""
    if not hasattr(signal, "setitimer"):
        return fn(*args)

    def _expire(signum, frame):  # type: ignore[no-untyped-def]
        raise TimeoutError(f"took longer than {seconds}s")

    previous = signal.signal(signal.SIGALRM, _expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn(*args)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize(
    ("pattern", "path"),
    [
        ("**" * 50 + "Q", PATH),
        ("**/" * 30 + "Q", "/".join("abcdefghijklmnopqrstuv")),
        ("*a" * 30 + "Q", "a" * 30 + "b"),
        ("?*" * 120 + "Q", PATH),
        ("[a-z]*" * 40 + "Q", "x" * 60),
    ],
)
def test_adversarial_globs_match_quickly(pattern: str, path: str) -> None:
    rules = IgnoreRules([pattern])
    started = time.perf_counter()
    assert _bounded(1.0, rules.matches, path) is False
    assert time.perf_counter() - started < 0.5


def test_many_long_globs_stay_fast() -> None:
    rules = IgnoreRules(["?*" * 120 + str(i) for i in range(64)])
    started = time.perf_counter()
    assert _bounded(2.0, rules.matches, PATH) is False
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    ("patterns", "path", "ignored"),
    [
        (["**/foo"], "foo", True),
        (["**/foo"], "x/y/foo", True),
        (["**/foo"], "afoo", False),
        (["a/**/b"], "a/b", True),
        (["a/**/b"], "a/x/y/b", True),
        (["a/**/b"], "a/xb", False),
        (["a/**"], "a/x/y", True),
        (["*" * 10 + ".lock"], "web/yarn.lock", True),
        (["**" * 10 + "Q"], "dir/Q", True),
        (["[!a-c]x"], "dx", True),
        (["[!a-c]x"], "bx", False),
        (["[]]x"], "]x", True),
        (["src/[a"], "src/[a/b.py", True),
        (["dist"], "/dist/x", True),
    ],
)
def test_glob_semantics(patterns: list[str], path: str, ignored: bool) -> None:
    assert IgnoreRules(patterns).matches(path) is ignored


@pytest.mark.parametrize(
    "patterns",
    [
        ["*.lock"] * 257,
        ["a" * 257],
        ["[z-a]"],
    ],
)
def test_out_of_bounds_or_malformed_globs_are_value_errors(patterns: list[str]) -> None:
    with pytest.raises(ValueError):
        IgnoreRules(patterns)


@pytest.mark.parametrize(
    "ignore",
    ['["[z-a]"]', '["' + "a" * 300 + '"]', "[" + ", ".join(['"x"'] * 300) + "]"],
)
def test_project_file_with_bad_ignore_is_a_config_error(tmp_path: Path, ignore: str) -> None:
    (tmp_path / cfg.PROJECT_FILE).write_text(f'room = "TEAM42"\nignore = {ignore}\n', encoding="utf-8")
    with pytest.raises(cfg.ConfigFileError, match="ignore"):
        cfg.load_config(tmp_path)


def test_project_file_with_valid_ignore_loads(tmp_path: Path) -> None:
    (tmp_path / cfg.PROJECT_FILE).write_text('room = "TEAM42"\nignore = ["*.lock", "dist/"]\n', encoding="utf-8")
    assert cfg.load_config(tmp_path).ignore == ("*.lock", "dist/")
