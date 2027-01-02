"""Which files a shell command is likely to write, for the hook's pre-check.

An agent's edit tools name the file they change; a shell command does not, so
before a command runs the hook asks this module for its likely write targets
and checks those with the room like any other edit. The parser is small and
conservative on purpose:

- It understands only what it can be sure of: output redirections (`>`, `>>`,
  `&>`, `>|`, `<>`), `tee`, `sed -i`, `perl -i`, `mv`, `cp`, `rm`, `touch`,
  `git checkout|restore -- <path>`, `git apply <patch>`, `git mv|rm`, and the
  common formatters and fixers (`prettier --write`, `black`, `ruff --fix` /
  `ruff format`, `eslint --fix`, `gofmt -w`, `cargo fmt`), through the usual
  wrappers (`sudo`, `env`, `time`, `timeout`, `xargs`, `npx`, `uv run`,
  `python -m`, `bash -c`, ...) and `cd dir && ...`.
- A word it cannot know statically (`$VAR`, `$(...)`, backticks, globs) is
  never guessed at: it is simply not a target.
- An unknown command has no targets. What it really changed is still found
  afterwards, by the daemon comparing git snapshots (hivelane/shell_watch.py).
- `analyze` never raises, and its work is bounded (MAX_COMMAND_CHARS,
  MAX_TOKENS, MAX_TARGETS, MAX_DEPTH).

It also says whether a command is certainly read-only (`ls`, `grep`, `git
status`, ... with no redirection to a file), so the hook can skip the daemon
round trip and the snapshot for the commands agents run most.

Standard library only and regex-free: it is imported on the hook path (see
hivelane/hook_fast.py), the first time a shell command is seen.
"""

from __future__ import annotations

import os

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Optional

MAX_COMMAND_CHARS = 64 * 1024
MAX_TOKENS = 4000
MAX_TARGETS = 50
# Nesting of `bash -c "..."` (and wrappers) followed.
MAX_DEPTH = 3
# git apply reads its patch to learn the paths, up to this much of it.
MAX_PATCH_BYTES = 256 * 1024

# Token kinds.
WORD = 0
OP = 1

SEPARATORS = frozenset({";", "&", "&&", "|", "||", "|&", "\n"})
# Redirections whose word is a file the command writes.
WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
# Redirections whose word is read (or a heredoc delimiter), never written.
READ_REDIRECTS = frozenset({"<", "<<", "<<-", "<<<", "<&"})
# `>&word`: a dup when the word is a number or "-", else bash's `&>word`.
DUP_REDIRECT = ">&"

# Never project files.
IGNORED_TARGET_PREFIXES = ("/dev/", "/proc/", "/sys/")

GLOB_CHARS = frozenset("*?[")
NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")

# Commands that never write a file on their own (a redirection still counts).
READ_ONLY_PROGRAMS = frozenset(
    {
        "ls",
        "ll",
        "la",
        "cat",
        "bat",
        "head",
        "tail",
        "less",
        "more",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "fd",
        "wc",
        "echo",
        "printf",
        "pwd",
        "which",
        "where",
        "type",
        "file",
        "stat",
        "du",
        "df",
        "tree",
        "diff",
        "cmp",
        "comm",
        "uniq",
        "cut",
        "tr",
        "jq",
        "yq",
        "true",
        "false",
        "test",
        "[",
        "[[",
        "date",
        "whoami",
        "uname",
        "hostname",
        "ps",
        "id",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "sleep",
        "cd",
        "pushd",
        "popd",
        "export",
        "unset",
        "alias",
        "set",
        "sha1sum",
        "sha256sum",
        "shasum",
        "md5",
        "md5sum",
        "column",
        "nl",
        "od",
        "xxd",
        "hexdump",
        "strings",
        "env",
        "printenv",
        "locale",
        "nproc",
        "uptime",
        "history",
        "man",
        "help",
        ":",
        "exit",
        "return",
    }
)
READ_ONLY_GIT = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "blame",
        "grep",
        "describe",
        "shortlog",
        "reflog",
        "cat-file",
        "rev-list",
        "merge-base",
        "name-rev",
        "whatchanged",
        "show-ref",
        "for-each-ref",
        "check-ignore",
        "count-objects",
        "fetch",
        "remote",
        "branch",
        "tag",
        "config",
        "help",
        "version",
        "--version",
    }
)
# find actions that write or run something.
FIND_WRITES = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"})

# Wrappers: (options that take a value, how many leading positionals to skip
# before the wrapped command).
WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "sudo": (frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"}), 0),
    "doas": (frozenset({"-u", "-C"}), 0),
    "command": (frozenset(), 0),
    "builtin": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "nohup": (frozenset(), 0),
    "time": (frozenset({"-f", "-o"}), 0),
    "nice": (frozenset({"-n"}), 0),
    "ionice": (frozenset({"-c", "-n", "-p"}), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e"}), 0),
    "timeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "xargs": (
        frozenset(
            {
                "-I",
                "-i",
                "-n",
                "-P",
                "-d",
                "-L",
                "-l",
                "-s",
                "-E",
                "-e",
                "-a",
                "--max-args",
                "--max-procs",
                "--delimiter",
                "--arg-file",
                "--replace",
            }
        ),
        0,
    ),
    "npx": (frozenset({"-p", "--package", "-c", "--call"}), 0),
    "bunx": (frozenset({"-p", "--package"}), 0),
    "pnpx": (frozenset(), 0),
    "watch": (frozenset({"-n", "-d"}), 0),
}
# `<tool> <subcommand> <command...>` runners.
RUNNERS: dict[str, frozenset[str]] = {
    "uv": frozenset({"run"}),
    "poetry": frozenset({"run"}),
    "pdm": frozenset({"run"}),
    "pipx": frozenset({"run"}),
    "hatch": frozenset({"run"}),
    "pnpm": frozenset({"exec", "dlx"}),
    "yarn": frozenset({"exec", "dlx", "run"}),
    "npm": frozenset({"exec", "x"}),
    "bun": frozenset({"x", "run"}),
    "rye": frozenset({"run"}),
}
RUNNER_VALUE_OPTS = frozenset(
    {
        "--with",
        "--python",
        "-p",
        "--package",
        "--from",
        "--project",
        "--directory",
        "--env-file",
        "--group",
        "--extra",
        "-w",
        "--workspace",
        "--filter",
        "-C",
        "--dir",
    }
)
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
PYTHONS = frozenset({"python", "python3", "py"})


# --- tokenizer ------------------------------------------------------------------


class _Word:
    """One shell word: its value as the shell would see it (quotes removed),
    and whether that value is known before the command runs."""

    __slots__ = ("value", "static")

    def __init__(self, value: str, static: bool) -> None:
        self.value = value
        self.static = static


def _skip_balanced(text: str, i: int, open_ch: str, close_ch: str) -> int:
    """Index just past the `close_ch` matching the `open_ch` before i,
    stepping over quotes; len(text) when it never closes."""
    depth = 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if ch == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _skip_dollar(text: str, i: int) -> int:
    """text[i] is "$": index past the expansion it starts."""
    n = len(text)
    if i + 1 >= n:
        return n
    nxt = text[i + 1]
    if nxt == "(":
        return _skip_balanced(text, i + 2, "(", ")")
    if nxt == "{":
        return _skip_balanced(text, i + 2, "{", "}")
    j = i + 1
    if nxt in NAME_CHARS:
        while j < n and text[j] in NAME_CHARS:
            j += 1
        return j
    return j + 1  # $?, $1, $@, ...


def tokenize(text: str) -> list[tuple[int, _Word | str]]:
    """[(WORD, _Word) | (OP, str)]. Heredoc bodies and comments are dropped."""
    tokens: list[tuple[int, _Word | str]] = []
    n = len(text)
    i = 0
    buf: list[str] = []
    in_word = False
    static = True
    heredocs: list[tuple[str, bool]] = []  # (delimiter, strip tabs) awaiting a newline
    want_delimiter: Optional[bool] = None  # set after << / <<-

    def end_word() -> None:
        nonlocal in_word, static, want_delimiter
        if in_word:
            word = _Word("".join(buf), static)
            tokens.append((WORD, word))
            if want_delimiter is not None:
                heredocs.append((word.value, want_delimiter))
                want_delimiter = None
        buf.clear()
        in_word = False
        static = True

    while i < n:
        if len(tokens) > MAX_TOKENS:
            break
        ch = text[i]
        if ch in " \t\r":
            end_word()
            i += 1
            continue
        if ch == "\n":
            end_word()
            tokens.append((OP, "\n"))
            i += 1
            # Heredoc bodies start on the next line: skip them whole.
            while heredocs:
                delimiter, strip = heredocs.pop(0)
                while i < n:
                    end = text.find("\n", i)
                    line = text[i:] if end < 0 else text[i:end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip else line) == delimiter:
                        break
            continue
        if ch == "#" and not in_word:
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        if ch == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2  # line continuation
                continue
            if i + 1 < n:
                buf.append(text[i + 1])
            in_word = True
            i += 2
            continue
        if ch == "'":
            end = text.find("'", i + 1)
            if end < 0:
                end = n
            buf.append(text[i + 1 : end])
            in_word = True
            i = end + 1
            continue
        if ch == '"':
            in_word = True
            i += 1
            while i < n and text[i] != '"':
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                    if text[i + 1] != "\n":
                        buf.append(text[i + 1])
                    i += 2
                    continue
                if c == "$":
                    static = False
                    j = _skip_dollar(text, i)
                    buf.append(text[i:j])
                    i = j
                    continue
                if c == "`":
                    static = False
                    end = text.find("`", i + 1)
                    end = n - 1 if end < 0 else end
                    buf.append(text[i : end + 1])
                    i = end + 1
                    continue
                buf.append(c)
                i += 1
            i += 1
            continue
        if ch == "$":
            static = False
            in_word = True
            j = _skip_dollar(text, i)
            buf.append(text[i:j])
            i = j
            continue
        if ch == "`":
            static = False
            in_word = True
            end = text.find("`", i + 1)
            end = n - 1 if end < 0 else end
            buf.append(text[i : end + 1])
            i = end + 1
            continue
        if ch in "<>" and in_word and buf and "".join(buf).isdigit() and static:
            # `2>file`: the number is the fd, not a word.
            buf.clear()
            in_word = False
        if ch in ";&|()<>":
            if ch in "()" and in_word:
                # `a(b`: part of a word only in odd cases (arrays); end it.
                end_word()
            end_word()
            two = text[i : i + 2]
            three = text[i : i + 3]
            if three in ("&>>", "<<<", "<<-"):
                op = three
            elif two in ("&&", "||", "|&", ">>", ">|", "&>", ">&", "<<", "<>", "<&", ";;"):
                op = two
            else:
                op = ch
            tokens.append((OP, op))
            if op in ("<<", "<<-"):
                want_delimiter = op == "<<-"
            i += len(op)
            continue
        if ch in GLOB_CHARS:
            static = False
        if ch == "~" and not in_word:
            home = os.environ.get("HOME") or ""
            if home and (i + 1 >= n or text[i + 1] in "/ \t\n;&|"):
                buf.append(home)
                in_word = True
                i += 1
                continue
            static = False
        buf.append(ch)
        in_word = True
        i += 1
    end_word()
    return tokens


# --- per-command analysis --------------------------------------------------------


class _Result:
    __slots__ = ("targets", "read_only", "cwd")

    def __init__(self, cwd: Optional[str]) -> None:
        self.targets: list[str] = []
        self.read_only = True
        self.cwd = cwd

    def add(self, word: _Word, cwd: Optional[str] = None) -> None:
        if not word.static or not word.value or len(self.targets) >= MAX_TARGETS:
            return
        if any(c in GLOB_CHARS for c in word.value):
            return  # a pattern the tool expands itself (`prettier --write "src/**"`)
        path = word.value
        base_dir = self.cwd if cwd is None else cwd
        if base_dir:
            # join, not isabs: an absolute path wins, and a rooted one
            # (`/x` on Windows) takes base_dir's drive on every Python
            # (3.12's isabs calls it absolute, 3.13's does not).
            path = os.path.join(base_dir, path)
        elif not os.path.isabs(path):
            return  # relative to a directory we cannot know
        path = os.path.normpath(path)
        if path.startswith(IGNORED_TARGET_PREFIXES) or path == "/dev/null":
            return
        if path not in self.targets:
            self.targets.append(path)


def _is_device(word: _Word) -> bool:
    """`>/dev/null`, `2>/dev/stderr`: not a file anyone edits."""
    return word.static and (word.value == "/dev/null" or word.value.startswith(IGNORED_TARGET_PREFIXES))


def _program(word: _Word) -> str:
    """`/usr/bin/sed` -> `sed`, `.venv/bin/black` -> `black`."""
    name = word.value.replace("\\", "/").rsplit("/", 1)[-1]
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _is_assignment(word: _Word) -> bool:
    eq = word.value.find("=")
    if eq <= 0:
        return False
    name = word.value[:eq]
    return not name[0].isdigit() and all(c in NAME_CHARS for c in name)


def _positionals(args: list[_Word], value_opts: frozenset[str] = frozenset()) -> list[_Word]:
    """The non-option arguments: after `--` everything; `--opt=value` and
    `-x` are skipped, and so is the value after an option in value_opts."""
    out: list[_Word] = []
    i = 0
    while i < len(args):
        value = args[i].value
        if value == "--":
            out.extend(args[i + 1 :])
            break
        if value in value_opts:
            i += 2
            continue
        if value.startswith("-") and len(value) > 1:
            i += 1
            continue
        out.append(args[i])
        i += 1
    return out


def _has(args: list[_Word], *flags: str) -> bool:
    for word in args:
        value = word.value
        if value == "--":
            return False
        if value in flags or any(value.startswith(f + "=") for f in flags if f.startswith("--")):
            return True
    return False


def _join(cwd: Optional[str], word: _Word) -> Optional[str]:
    if not word.static:
        return None
    if cwd:  # as in _Analysis: join gives a rooted path cwd's drive
        return os.path.normpath(os.path.join(cwd, word.value))
    return os.path.normpath(word.value) if os.path.isabs(word.value) else None


def _sed(args: list[_Word], res: _Result) -> None:
    inplace = False
    script = False
    positional: list[_Word] = []
    i = 0
    while i < len(args):
        value = args[i].value
        i += 1
        if value == "--":
            positional.extend(args[i:])
            break
        if value.startswith("--"):
            if value == "--in-place" or value.startswith("--in-place="):
                inplace = True
            elif value in ("--expression", "--file"):
                script = True
                i += 1
            elif value.startswith(("--expression=", "--file=")):
                script = True
            elif value == "--line-length":
                i += 1
            continue
        if value.startswith("-") and len(value) > 1:
            cluster = value[1:]
            for k, c in enumerate(cluster):
                if c == "i":
                    inplace = True
                    if k == len(cluster) - 1 and i < len(args):
                        # BSD sed: `-i ''` / `-i .bak` take the suffix as the
                        # next word; GNU sed's `-i` takes none.
                        nxt = args[i].value
                        if nxt == "" or (nxt.startswith(".") and len(nxt) <= 10 and "/" not in nxt):
                            i += 1
                    break  # the rest of the cluster is the suffix
                if c in "ef":
                    script = True
                    if k == len(cluster) - 1:
                        i += 1
                    break
                if c == "l":
                    if k == len(cluster) - 1:
                        i += 1
                    break
            continue
        positional.append(args[i - 1])
    if not inplace:
        return
    res.read_only = False
    for word in positional[0 if script else 1 :]:
        res.add(word)


def _perl(args: list[_Word], res: _Result) -> None:
    res.read_only = False
    inplace = False
    code = False
    positional: list[_Word] = []
    i = 0
    while i < len(args):
        value = args[i].value
        i += 1
        if value == "--":
            positional.extend(args[i:])
            break
        if value.startswith("-") and len(value) > 1 and not positional:
            cluster = value[1:]
            for k, c in enumerate(cluster):
                if c == "i":
                    inplace = True
                    break  # the rest is the backup extension
                if c in "eE":
                    code = True
                    if k == len(cluster) - 1:
                        i += 1
                    break
                if c in "IMmlx0dDC":
                    break  # takes the rest of the cluster as its value
            continue
        positional.append(args[i - 1])
    if not inplace:
        return
    for word in positional[0 if code else 1 :]:
        res.add(word)


def _move_like(args: list[_Word], res: _Result, *, keep_sources: bool) -> None:
    """mv / cp: the destination (a file, or each source's name inside a
    directory) and, for mv, the sources too."""
    res.read_only = False
    target_dir: Optional[_Word] = None
    no_target_dir = False
    positional: list[_Word] = []
    i = 0
    while i < len(args):
        word = args[i]
        value = word.value
        i += 1
        if value == "--":
            positional.extend(args[i:])
            break
        if value in ("-t", "--target-directory"):
            if i < len(args):
                target_dir = args[i]
            i += 1
            continue
        if value.startswith("--target-directory="):
            target_dir = _Word(value.split("=", 1)[1], word.static)
            continue
        if value in ("-S", "--suffix"):
            i += 1
            continue
        if value in ("-T", "--no-target-directory"):
            no_target_dir = True
            continue
        if value.startswith("-") and len(value) > 1:
            continue
        positional.append(word)
    if target_dir is not None:
        sources, dest = positional, target_dir
    elif len(positional) >= 2:
        sources, dest = positional[:-1], positional[-1]
    else:
        return
    if keep_sources:
        for word in sources:
            res.add(word)
    dest_path = _join(res.cwd, dest)
    if dest_path is None:
        return
    into_dir = target_dir is not None or (
        not no_target_dir and (dest.value.endswith("/") or len(sources) > 1 or os.path.isdir(dest_path))
    )
    if not into_dir:
        res.add(dest)
        return
    for word in sources:
        if word.static:
            name = os.path.basename(os.path.normpath(word.value))
            if name:
                res.add(_Word(os.path.join(dest_path, name), True))


def _files_cmd(args: list[_Word], res: _Result, value_opts: frozenset[str] = frozenset()) -> None:
    res.read_only = False
    for word in _positionals(args, value_opts):
        res.add(word)


def _patch_paths(text: str, strip: int, directory: str) -> list[str]:
    """Worktree paths a unified diff (git apply's input) writes."""
    out: list[str] = []

    def take(raw: str) -> None:
        raw = raw.strip().split("\t", 1)[0]
        if raw.startswith('"') and raw.endswith('"'):
            raw = raw[1:-1]
        if not raw or raw == "/dev/null":
            return
        parts = raw.split("/")
        if strip:
            parts = parts[strip:]
        path = "/".join(parts)
        if directory:
            path = directory.rstrip("/") + "/" + path
        if path and path not in out:
            out.append(path)

    for line in text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            take(line[4:])
        elif line.startswith(("rename to ", "rename from ", "copy to ")):
            # git's extended headers carry the path without a prefix.
            raw = line.split(" ", 2)[2]
            parts_dir = (directory.rstrip("/") + "/") if directory else ""
            if raw and parts_dir + raw not in out:
                out.append(parts_dir + raw)
        if len(out) >= MAX_TARGETS:
            break
    return out


def _git(args: list[_Word], res: _Result) -> None:
    cwd = res.cwd
    i = 0
    while i < len(args):
        value = args[i].value
        if value == "-C":
            if i + 1 < len(args):
                cwd = _join(cwd, args[i + 1])
            i += 2
            continue
        if value in ("-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"):
            i += 2
            continue
        if value.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return
    sub = args[i].value
    rest = args[i + 1 :]
    if sub in READ_ONLY_GIT:
        return
    res.read_only = False
    saved = res.cwd
    res.cwd = cwd
    try:
        if sub == "checkout":
            values = [w.value for w in rest]
            if "--" in values:
                for word in rest[values.index("--") + 1 :]:
                    res.add(word)
        elif sub == "restore":
            if _has(rest, "--staged", "-S") and not _has(rest, "--worktree", "-W"):
                return
            for word in _positionals(rest, frozenset({"-s", "--source", "--pathspec-from-file"})):
                res.add(word)
        elif sub == "rm":
            if not _has(rest, "--cached"):
                for word in _positionals(rest, frozenset({"--pathspec-from-file"})):
                    res.add(word)
        elif sub == "mv":
            _move_like(rest, res, keep_sources=True)
        elif sub == "apply":
            if _has(rest, "--check", "--stat", "--numstat", "--summary") and not _has(rest, "--apply"):
                return
            if _has(rest, "--cached") and not _has(rest, "--index"):
                return
            strip = 1
            directory = ""
            for word in rest:
                if word.value.startswith("-p") and word.value[2:].isdigit():
                    strip = int(word.value[2:])
                elif word.value.startswith("--directory="):
                    directory = word.value.split("=", 1)[1]
            for word in _positionals(rest, frozenset({"--exclude", "--include", "--directory", "-C", "--whitespace"})):
                path = _join(cwd, word)
                if path is None:
                    continue
                try:
                    with open(path, "rb") as handle:
                        text = handle.read(MAX_PATCH_BYTES).decode("utf-8", "replace")
                except OSError:
                    continue
                for rel in _patch_paths(text, strip, directory):
                    res.add(_Word(rel, True))
    finally:
        res.cwd = saved


def _formatter(prog: str, args: list[_Word], res: _Result) -> bool:
    """The formatters and fixers. False when prog is none of them."""
    if prog == "prettier":
        if _has(args, "--write", "-w"):
            _files_cmd(args, res, PRETTIER_VALUE_OPTS)
        return True
    if prog == "black":
        if not _has(args, "--check", "--diff", "-c", "--code", "--version", "-h", "--help"):
            _files_cmd(args, res, BLACK_VALUE_OPTS)
        return True
    if prog == "ruff":
        sub = args[0].value if args and not args[0].value.startswith("-") else ""
        rest = args[1:] if sub else args
        if sub == "format":
            if not _has(rest, "--check", "--diff"):
                _files_cmd(rest, res, RUFF_VALUE_OPTS)
        elif sub in ("check", "") and _has(rest, "--fix", "--unsafe-fixes") and not _has(rest, "--no-fix", "--diff"):
            _files_cmd(rest, res, RUFF_VALUE_OPTS)
        for k, word in enumerate(rest):
            if word.value in ("-o", "--output-file") and k + 1 < len(rest):
                res.read_only = False
                res.add(rest[k + 1])
            elif word.value.startswith("--output-file="):
                res.read_only = False
                res.add(_Word(word.value.split("=", 1)[1], word.static))
        return True
    if prog == "eslint":
        if _has(args, "--fix"):
            _files_cmd(args, res, ESLINT_VALUE_OPTS)
        for k, word in enumerate(args):
            if word.value in ("-o", "--output-file") and k + 1 < len(args):
                res.read_only = False
                res.add(args[k + 1])
        return True
    if prog in ("gofmt", "goimports"):
        if _has(args, "-w", "-w=true", "--w"):
            _files_cmd(args, res, frozenset({"-r", "-local"}))
        return True
    if prog == "cargo":
        if args and args[0].value == "fmt" and not _has(args[1:], "--check"):
            # The whole crate: no file names to check, the snapshot sees what changed.
            res.read_only = False
        elif not args or args[0].value not in ("--version", "-V", "help"):
            res.read_only = False
        return True
    return False


PRETTIER_VALUE_OPTS = frozenset(
    {
        "--config",
        "--ignore-path",
        "--plugin",
        "--parser",
        "--log-level",
        "--cache-location",
        "--cache-strategy",
        "--print-width",
        "--tab-width",
        "--trailing-comma",
        "--arrow-parens",
        "--end-of-line",
        "--prose-wrap",
        "--quote-props",
        "--embedded-language-formatting",
        "--html-whitespace-sensitivity",
        "--stdin-filepath",
        "--config-precedence",
        "--cursor-offset",
        "--range-start",
        "--range-end",
        "--object-wrap",
        "--experimental-operator-position",
    }
)
BLACK_VALUE_OPTS = frozenset(
    {
        "-l",
        "--line-length",
        "-t",
        "--target-version",
        "--config",
        "--include",
        "--exclude",
        "--extend-exclude",
        "--force-exclude",
        "--stdin-filename",
        "-W",
        "--workers",
        "--python-cell-magics",
        "--required-version",
        "--enable-unstable-feature",
    }
)
RUFF_VALUE_OPTS = frozenset(
    {
        "--config",
        "--select",
        "--ignore",
        "--extend-select",
        "--extend-ignore",
        "--per-file-ignores",
        "--extend-per-file-ignores",
        "--line-length",
        "--target-version",
        "--exclude",
        "--extend-exclude",
        "--cache-dir",
        "--output-format",
        "--stdin-filename",
        "--fixable",
        "--unfixable",
        "-o",
        "--output-file",
        "--range",
        "--extend-fixable",
        "--dependency-graph",
    }
)
ESLINT_VALUE_OPTS = frozenset(
    {
        "-c",
        "--config",
        "--ext",
        "--parser",
        "--parser-options",
        "--resolve-plugins-relative-to",
        "--rulesdir",
        "--plugin",
        "--rule",
        "--env",
        "--global",
        "--ignore-path",
        "--ignore-pattern",
        "-f",
        "--format",
        "-o",
        "--output-file",
        "--max-warnings",
        "--cache-location",
        "--cache-strategy",
        "--stdin-filename",
        "--fix-type",
        "--flag",
        "--concurrency",
        "--report-unused-disable-directives-severity",
    }
)


def _unwrap(words: list[_Word]) -> list[_Word]:
    """Drop assignments and wrappers (`sudo`, `env X=1`, `npx`, `uv run`,
    `python -m`) in front of the real command."""
    for _ in range(8):
        while words and _is_assignment(words[0]):
            words = words[1:]
        if not words or not words[0].static:
            return words
        prog = _program(words[0])
        if prog == "env":
            i = 1
            while i < len(words):
                value = words[i].value
                if value in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                    i += 2
                elif value.startswith("-") or _is_assignment(words[i]):
                    i += 1
                else:
                    break
            if i >= len(words):
                return words[:1]  # bare `env`: prints the environment
            words = words[i:]
            continue
        if prog in WRAPPERS:
            value_opts, skip = WRAPPERS[prog]
            i = 1
            while i < len(words) and words[i].value.startswith("-") and words[i].value != "--":
                i += 2 if words[i].value in value_opts else 1
            if i < len(words) and words[i].value == "--":
                i += 1
            i += skip
            if i >= len(words):
                return words[:1]
            words = words[i:]
            continue
        if prog in RUNNERS and len(words) > 1 and words[1].value in RUNNERS[prog]:
            i = 2
            while i < len(words) and words[i].value.startswith("-") and words[i].value != "--":
                i += 2 if words[i].value in RUNNER_VALUE_OPTS else 1
            if i < len(words) and words[i].value == "--":
                i += 1
            if i >= len(words):
                return words[:1]
            words = words[i:]
            continue
        if prog in PYTHONS or (prog.startswith("python3.") and prog[8:].isdigit()):
            if len(words) > 2 and words[1].value == "-m":
                words = words[2:]
                continue
            return words
        return words
    return words


def _simple(words: list[_Word], res: _Result, depth: int) -> None:
    """One simple command's targets and read-only-ness, into res."""
    words = _unwrap(words)
    if not words:
        return
    head = words[0]
    if not head.static:
        res.read_only = False
        return
    prog = _program(head)
    args = words[1:]
    if prog in ("cd", "pushd"):
        if len(args) == 1 and args[0].value != "-":
            res.cwd = _join(res.cwd, args[0])
        elif not args:
            res.cwd = os.environ.get("HOME") or None
        else:
            res.cwd = None
        return
    if prog == "popd":
        res.cwd = None
        return
    if prog in SHELLS:
        for k, word in enumerate(args):
            if word.value == "-c" or (
                word.value.startswith("-") and not word.value.startswith("--") and "c" in word.value
            ):
                if k + 1 < len(args) and args[k + 1].static and depth < MAX_DEPTH:
                    _analyze_into(args[k + 1].value, res, depth + 1)
                else:
                    res.read_only = False
                return
        res.read_only = False  # a script: anything could happen
        return
    if prog in ("eval", "source", "."):
        res.read_only = False  # runs code we cannot see
        return
    if prog == "find":
        if any(w.value in FIND_WRITES for w in args):
            res.read_only = False
        return
    if prog == "sort":
        for k, word in enumerate(args):
            if word.value in ("-o", "--output") and k + 1 < len(args):
                res.read_only = False
                res.add(args[k + 1])
            elif word.value.startswith("--output="):
                res.read_only = False
                res.add(_Word(word.value.split("=", 1)[1], word.static))
        return
    if prog == "tee":
        _files_cmd(args, res)
        return
    if prog == "sed":
        _sed(args, res)
        return
    if prog == "perl":
        _perl(args, res)
        return
    if prog == "mv":
        _move_like(args, res, keep_sources=True)
        return
    if prog == "cp":
        _move_like(args, res, keep_sources=False)
        return
    if prog in ("rm", "unlink"):
        _files_cmd(args, res)
        return
    if prog == "touch":
        _files_cmd(args, res, frozenset({"-d", "-t", "-r", "-A", "--date", "--reference"}))
        return
    if prog == "git":
        _git(args, res)
        return
    if _formatter(prog, args, res):
        return
    if prog in READ_ONLY_PROGRAMS:
        return
    res.read_only = False


def _analyze_into(command: str, res: _Result, depth: int) -> None:
    tokens = tokenize(command[:MAX_COMMAND_CHARS])
    words: list[_Word] = []
    cwd_stack: list[Optional[str]] = []
    i = 0
    n = len(tokens)
    while i < n:
        value = tokens[i][1]
        i += 1
        if isinstance(value, _Word):
            words.append(value)
            continue
        op = value
        if op in WRITE_REDIRECTS or op == DUP_REDIRECT:
            if i < n and isinstance(word := tokens[i][1], _Word):
                i += 1
                if op == DUP_REDIRECT and (word.value.isdigit() or word.value == "-"):
                    continue
                if not _is_device(word):
                    res.read_only = False
                    res.add(word)
            continue
        if op in READ_REDIRECTS:
            if i < n and tokens[i][0] == WORD:
                i += 1
            continue
        if op in SEPARATORS or op in ("(", ")", ";;"):
            if words:
                _simple(words, res, depth)
                words = []
            if op == "(":
                cwd_stack.append(res.cwd)
            elif op == ")" and cwd_stack:
                res.cwd = cwd_stack.pop()
            continue
    if words:
        _simple(words, res, depth)


def analyze(command: object, cwd: str = "") -> tuple[list[str], bool]:
    """(likely write targets, certainly read-only) for one shell command.

    Targets are absolute and normalised against `cwd` (and any `cd` in the
    command); a relative path is dropped when the directory it is relative
    to cannot be known. Never raises: anything unexpected reads as "no
    targets, not read-only", so the daemon's snapshot still runs.
    """
    try:
        if not isinstance(command, str) or not command.strip():
            return [], False
        res = _Result(cwd or None)
        _analyze_into(command, res, 0)
        return res.targets, res.read_only and not res.targets
    except Exception:  # noqa: BLE001 - parsing must never break the hook
        return [], False


def write_targets(command: object, cwd: str = "") -> list[str]:
    """Just the targets of analyze()."""
    return analyze(command, cwd)[0]
