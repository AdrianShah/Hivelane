"""The contract every agent hook adapter implements, and the run-time half of it.

An adapter is a plain module (registered in hivelane.adapters.REGISTRY) that
exposes:

    ID: str                       agent id, as in `hivelane hook <id>`
    LABEL: str                    human name
    EXECUTABLES / CONFIG_DIRS     how hivelane.detect spots the agent
    CAPABILITIES: dict            {"can_block", "has_intent", "has_post_edit"}

    normalize(payload: dict) -> list[dict]
        Native hook stdin payload -> NormalizedEvent-shaped dicts (every
        EVENT_FIELDS key present). [] when hivelane does not care or the
        payload is malformed. Never raises. A list because one native call
        can touch several files (Codex's apply_patch); every pre_edit in it
        is checked with the daemon and the strictest ack wins.
    render(event: dict, ack: Any) -> HookOutput
        Daemon ack -> what the hook prints and its exit status. Anything that
        is not a well-formed warn/block reads as allow (fail open). A block is
        never rendered as an allow, and a warn never auto-approves. Never
        raises.
        A `turn_end` ack is the exception: it may carry what to do next
        (ack_continue), rendered in the agent's own "keep going" form and
        never as a permission decision. Anything else lets the agent stop.
    render_notice(event: dict, message: str) -> HookOutput
        A user-visible notice (daemon offline) that decides nothing.
    settings_path(scope_root: Optional[Path]) -> Path
    install(scope_root) -> list[str]      events added ([] = already there)
    uninstall(scope_root) -> list[str]    events removed
    is_installed(scope_root) -> bool
        scope_root None means the user's global config. Idempotent; an entry
        is hivelane's when its command parses as `hivelane hook <id>`
        (parse_hook_command), and a user-customised command is kept on
        reinstall. An unreadable or unparseable config file raises
        SettingsError and is never overwritten.

`hivelane hook` imports this module around every edit, so it holds what a hook
needs while it runs: events, reading files, reading an ack and wording the
answer. Standard library only, and no json package or pathlib. Everything that
edits a settings file (parse_hook_command and SettingsError too) is in
hivelane.adapters.hook_install, which the install methods below import when
they are called, so that no hook ever loads it.
"""

from __future__ import annotations

import os

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any, Optional

    from hivelane.adapters.hook_install import (
        SettingsError as SettingsError,
        has_hivelane_hooks as has_hivelane_hooks,
        hivelane_on_path as hivelane_on_path,
        hook_command_for as hook_command_for,
        inside_root as inside_root,
        load_settings as load_settings,
        merge_hooks as merge_hooks,
        read_settings as read_settings,
        remove_hooks as remove_hooks,
        save_settings as save_settings,
    )
else:
    # Names that moved to hook_install and that cli, detect, agent_docs and
    # turn_end_hooks still read from here. Looked up on use: importing them
    # would load the install half around every edit. New code imports
    # hook_install itself, and a test must patch the name there.
    _INSTALL_NAMES = frozenset({
        "SettingsError", "has_hivelane_hooks", "hivelane_on_path", "hook_command_for", "inside_root",
        "load_settings", "merge_hooks", "read_settings", "remove_hooks", "save_settings",
    })

    def __getattr__(name):
        if name not in _INSTALL_NAMES:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        from hivelane.adapters import hook_install

        return getattr(hook_install, name)

# Display/back-compat only: ownership is decided by parse_hook_command, never
# by this substring.
HOOK_MARKER = "hivelane hook"

# Every NormalizedEvent field, so a dict built here serializes to exactly the
# JSON the pydantic model would (None fields included, as model_dump_json does).
EVENT_FIELDS: tuple[str, ...] = (
    "kind",
    "agent",
    "session_id",
    "cwd",
    "prompt",
    "file_path",
    "old_content",
    "new_content",
    "tool",
    # Optional Phase 3 fields. edit_hints: [{"old": str, "new": str}] for
    # string-replacement edits (lets the daemon predict touched lines); plan
    # events carry summary plus candidate files/symbols pulled from the text.
    "edit_hints",
    "summary",
    "files",
    "symbols",
    # Inside a subagent: which one (see hivelane.events.NormalizedEvent).
    "subagent_id",
    "subagent_type",
    # A plan event's steps ([{"content", "status"[, "id"]}], see plan_step),
    # which become the agent's room tasks; plan_partial: they update single
    # steps instead of listing the whole plan.
    "steps",
    "plan_partial",
    # pre_shell / post_shell: the command (capped at MAX_COMMAND_CHARS) and
    # the agent's tool call id; the likely write targets go in `files`.
    "command",
    "call_id",
    # explore events (reads / searches, hivelane/exploration.py): a search's
    # pattern; None for a plain read.
    "search", "hold",
    # turn_end (hivelane/autopilot.py): already continuing from a stop hook.
    "stop_active",
)

# The only event kinds whose ack may decide anything: an agent's edit tool,
# and a shell command about to run (see shell_event).
DECIDING_KINDS: tuple[str, ...] = ("pre_edit", "pre_shell")

DECISIONS: tuple[str, ...] = ("allow", "warn", "block")
STRICTNESS = {"allow": 0, "warn": 1, "block": 2}


class HookOutput:
    """What one hook invocation prints to stdout and exits with."""

    __slots__ = ("stdout", "exit_code")

    def __init__(self, stdout: str = "", exit_code: int = 0) -> None:
        self.stdout = stdout
        self.exit_code = exit_code

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, HookOutput)
            and self.stdout == other.stdout
            and self.exit_code == other.exit_code
        )

    def __repr__(self) -> str:
        return f"HookOutput(stdout={self.stdout!r}, exit_code={self.exit_code})"


PROCEED = HookOutput()


def make_event(agent: str, kind: str, session_id: str, cwd: str, **fields: Any) -> dict[str, Any]:
    event: dict[str, Any] = dict.fromkeys(EVENT_FIELDS)
    event.update(kind=kind, agent=agent, session_id=session_id, cwd=cwd, **fields)
    return event


MAX_HINT_CHARS = 20000
MAX_HINTS = 50


def string_hints(edits: Any, old_key: str = "old_string", new_key: str = "new_string") -> Optional[list[dict[str, str]]]:
    """[{"old", "new"}] from string-replacement edits (dicts carrying old/new
    strings), so the daemon can predict which lines an edit touches. None
    when there is nothing usable."""
    if isinstance(edits, dict):
        edits = [edits]
    if not isinstance(edits, list):
        return None
    hints: list[dict[str, str]] = []
    for edit in edits[:MAX_HINTS]:
        if not isinstance(edit, dict):
            continue
        old, new = edit.get(old_key), edit.get(new_key)
        if not isinstance(new, str):
            new = ""
        # A too-long side drops the hint: "" for `new` would read as a deletion.
        if isinstance(old, str) and old and len(old) <= MAX_HINT_CHARS and len(new) <= MAX_HINT_CHARS:
            hints.append({"old": old, "new": new})
    return hints or None


# A whole-file write's new content is sent as a hint up to this size (the
# daemon's symbol extraction skips larger files anyway).
MAX_WRITE_HINT_CHARS = 200_000


def write_hints(content: Any) -> Optional[list[dict[str, str]]]:
    """[{"write": content}] for a tool that replaces the whole file, so the
    daemon can diff it against the current content and predict which lines
    (and so which functions) actually change. None when unusable."""
    if not isinstance(content, str) or len(content) > MAX_WRITE_HINT_CHARS:
        return None
    return [{"write": content}]


# File extensions a plan's path-like token must end with to be a file candidate.
PLAN_FILE_EXTENSIONS: tuple[str, ...] = (
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java",
    ".cs", ".rb", ".kt", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".php", ".scala",
    ".vue", ".svelte", ".css", ".scss", ".html", ".md", ".toml", ".yaml", ".yml", ".json",
    ".sql", ".sh",
)
_TOKEN_STRIP = "`'\"()[]{}<>,;:!?*"
_IDENT_EXTRA = "._$"
MAX_PLAN_TEXT = 8000
MAX_PLAN_ITEMS = 50


def plan_candidates(text: str) -> tuple[list[str], list[str]]:
    """Candidate file paths and symbol names mentioned in plan text.

    Stdlib-only and regex-free (the hook path cannot afford `re`): files are
    whitespace tokens ending in a known extension; symbols are backticked
    identifiers such as `Room.check_edit` or `foo()`. The daemon matches the
    file candidates against the repo's tracked files.
    """
    files: list[str] = []
    found: list[str] = []
    text = text[:MAX_PLAN_TEXT]
    for raw in text.split():
        token = raw.strip(_TOKEN_STRIP).rstrip(".")
        if "://" in token:
            continue  # a URL, not a repo file
        if "." in token and token.lower().endswith(PLAN_FILE_EXTENSIONS) and token not in files:
            files.append(token)
    for index, chunk in enumerate(text.split("`")):
        if index % 2 == 0:
            continue
        name = chunk.strip()
        if name.endswith("()"):
            name = name[:-2]
        if (
            name
            and len(name) <= 120
            and (name[0].isalpha() or name[0] == "_")
            and all(ch.isalnum() or ch in _IDENT_EXTRA for ch in name)
            and not name.lower().endswith(PLAN_FILE_EXTENSIONS)
            and name not in found
        ):
            found.append(name)
    return files[:MAX_PLAN_ITEMS], found[:MAX_PLAN_ITEMS]


def turn_end_event(agent: str, session_id: str, cwd: str, stop_active: Any) -> Optional[dict[str, Any]]:
    """The agent finished its turn and is about to go idle. stop_active: it
    only ran on because a stop hook told it to. How long the hook can wait
    (`hold`) comes from the installed command, so hook_fast fills it in.

    None without a session id: work handed to a chat nobody can name could
    be handed to a second one as well."""
    if not session_id:
        return None
    return make_event(agent, "turn_end", session_id, cwd, stop_active=stop_active is True)


def plan_event(
    agent: str,
    session_id: str,
    cwd: str,
    summary: str,
    tool: Any = None,
    steps: Optional[list[dict[str, str]]] = None,
    partial: bool = False,
) -> Optional[dict[str, Any]]:
    """A `plan` event. steps (from plan_steps) become the agent's room
    tasks; partial means they update single steps rather than list the
    whole plan (a step missing from a whole list was removed)."""
    summary = summary.strip()
    if not summary and not steps:
        return None
    files, symbols = plan_candidates(summary) if summary else ([], [])
    event = make_event(
        agent, "plan", session_id, cwd, summary=summary[:MAX_PLAN_TEXT] if summary else None,
        files=files, symbols=symbols, tool=tool,
    )
    if steps:
        event["steps"] = steps
        event["plan_partial"] = True if partial else None
    return event


# Steps of one plan event, and how much of each step's text is kept.
MAX_PLAN_STEPS = 50
MAX_STEP_CHARS = 200
STEP_STATUSES = ("pending", "in_progress", "completed", "removed")
_STEP_STATUS_ALIASES = {"deleted": "removed", "cancelled": "removed", "done": "completed", "active": "in_progress"}


def plan_step(content: Any, status: Any, step_id: Any = None) -> Optional[dict[str, str]]:
    """One step as the daemon reads it: {"content", "status"[, "id"]}.
    content may be empty when an id says which step (an update of its
    status alone); None when there is nothing to go on."""
    text = " ".join(content.split())[:MAX_STEP_CHARS] if isinstance(content, str) else ""
    state = status.strip().lower() if isinstance(status, str) else "pending"
    state = _STEP_STATUS_ALIASES.get(state, state)
    if state not in STEP_STATUSES:
        state = "pending"
    ident = str(step_id).strip()[:64] if isinstance(step_id, (str, int)) and not isinstance(step_id, bool) else ""
    if not text and not ident:
        return None
    step = {"content": text, "status": state}
    if ident:
        step["id"] = ident
    return step


def plan_steps(items: Any, content_key: str = "content", status_key: str = "status", id_key: str = "id") -> list[dict[str, str]]:
    """plan_step for each dict in a native todo / plan list (capped)."""
    if not isinstance(items, list):
        return []
    steps: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        step = plan_step(item.get(content_key), item.get(status_key), item.get(id_key))
        if step is not None and step["content"]:
            steps.append(step)
        if len(steps) >= MAX_PLAN_STEPS:
            break
    return steps


# --- explore events (reads and searches; hivelane/exploration.py) -------------

# A shared exploration note is capped by the daemon too; this is the
# adapter's own bound on room text reaching the model.
MAX_CONTEXT_CHARS = 700
MAX_EXPLORE_PATHS = 20
MAX_SEARCH_CHARS = 200


def explore_event(
    agent: str,
    session_id: str,
    cwd: str,
    paths: Any,
    *,
    search: Any = None,
    tool: Any = None,
    **fields: Any,
) -> Optional[dict[str, Any]]:
    """An `explore` event for a read (paths: the files read) or a search
    (search: its pattern, paths: its scope, default the cwd). None when
    there is nothing to record. Paths are made absolute against cwd."""
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list):
        paths = []
    clean = [absolute(p, cwd) for p in paths if isinstance(p, str) and p and "\0" not in p][:MAX_EXPLORE_PATHS]
    is_search = search is not None
    if is_search and not clean and cwd:
        clean = [os.path.normpath(cwd)]
    if not clean:
        return None
    pattern = search[:MAX_SEARCH_CHARS] if isinstance(search, str) else ("" if is_search else None)
    return make_event(
        agent, "explore", session_id, cwd, file_path=clean[0], files=clean[1:] or None, tool=tool,
        search=pattern, **fields,
    )


def context_note(ack: Any) -> str:
    """The ack's shared exploration note, sanitised; "" when there is none.
    Context only: it never carries or implies a decision."""
    if not isinstance(ack, dict):
        return ""
    return clean_text(ack.get("context"), MAX_CONTEXT_CHARS) if isinstance(ack.get("context"), str) else ""


# Shell commands an agent reads files with (Codex has no Read tool), by
# command name: which arguments are paths, and whether it is a search.
_SHELL_READERS = ("cat", "head", "tail", "less", "more", "nl", "bat", "sed", "wc", "view")
_SHELL_SEARCHERS = ("rg", "grep", "ag", "ack", "fd", "find", "ls", "tree")
_SHELL_SEPARATORS = ("|", "||", "&&", ";", "&")
_VALUE_FLAGS = {"head": ("-n", "-c"), "tail": ("-n", "-c"), "sed": ("-e", "-f"), "wc": ()}


def split_command(command: str) -> list[str]:
    """Whitespace-separated words, honouring '...' and "..." quoting (enough
    for both sh and cmd command lines; backslashes are kept literally, as
    Windows paths need)."""
    words: list[str] = []
    current: list[str] = []
    quote = ""
    started = False
    for ch in command:
        if quote:
            if ch == quote:
                quote = ""
            else:
                current.append(ch)
        elif ch in "'\"":
            quote = ch
            started = True
        elif ch.isspace():
            if started or current:
                words.append("".join(current))
                current, started = [], False
        else:
            current.append(ch)
    if started or current:
        words.append("".join(current))
    return words


def _spaced_separators(command: str) -> str:
    """`command` with spaces around unquoted `;`, `|` and `&&` and newlines as
    `;`, so that `cat a.py; ls` does not read a file called "a.py;"."""
    out: list[str] = []
    quote = ""
    previous = ""
    for i, ch in enumerate(command):
        following = command[i + 1 : i + 2]
        if quote:
            quote = "" if ch == quote else quote
            out.append(ch)
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "\n":
            out.append(" ; ")
        elif ch in ";|" or (ch == "&" and "&" in (previous, following)):
            double = ch in "|&" and previous == ch
            if double:
                out[-1] = out[-1].rstrip()  # the second half of || or &&
            out.append(f"{ch} " if double else f" {ch} ")
        else:
            out.append(ch)
        previous = ch
    return "".join(out)


def _is_stderr_redirect(word: str) -> bool:
    """`2>/dev/null`, `2>&1`: says nothing about what is read."""
    return word.startswith("2>") or word == "&>/dev/null"


def shell_reads(command: Any) -> tuple[list[str], Optional[str], list[str]]:
    """(files read, search pattern or None, search scopes) from a simple
    shell command line: `cat a b`, `sed -n '1,80p' f`, `rg -n foo src/`.
    Only the first pipeline stage of each `&&` / `;` part is looked at;
    anything it cannot parse confidently yields nothing (best effort, no
    regex: this runs on the hook path)."""
    if isinstance(command, list):
        words = [w for w in command if isinstance(w, str)]
        if len(words) >= 3 and words[0].rsplit("/", 1)[-1] in ("bash", "sh", "zsh") and words[1] in ("-c", "-lc"):
            return shell_reads(words[2])
        command = " ".join(words)
    if not isinstance(command, str) or len(command) > 4000:
        return [], None, []
    files: list[str] = []
    scopes: list[str] = []
    pattern: Optional[str] = None
    stage: list[str] = []
    stages: list[list[str]] = []
    after_pipe = False
    for word in split_command(_spaced_separators(command)) + [";"]:
        if word in _SHELL_SEPARATORS:
            if stage and not after_pipe:
                stages.append(stage)
            after_pipe = word == "|"
            stage = []
            continue
        stage.append(word)
    where = ""
    for words in stages:
        name = words[0].rsplit("/", 1)[-1]
        args = [a for a in words[1:] if not _is_stderr_redirect(a)]
        if name == "cd":
            # `cd server && cat a.py` reads server/a.py. A directory only the
            # shell knows leaves the rest of the line unplaced.
            if len(args) != 1 or args[0].startswith(("-", "~")) or "$" in args[0] or "`" in args[0]:
                break
            where = os.path.join(where, args[0])
            continue
        if any(a.startswith(("<", ">")) or "$(" in a or "`" in a for a in args):
            continue
        if name == "sed" and any(a.startswith(("-i", "--in-place", "-ni", "-Ei", "-ri")) for a in args):
            continue  # an edit (hivelane.shell_parse), not a read
        if name in _SHELL_READERS:
            skip_next = False
            positional: list[str] = []
            for arg in args:
                if skip_next:
                    skip_next = False
                    continue
                if arg.startswith("-"):
                    # head -n 40 / sed -e SCRIPT: the value is not a path.
                    skip_next = arg in _VALUE_FLAGS.get(name, ())
                    continue
                positional.append(arg)
            if name == "sed" and positional and not any(a in ("-e", "-f") for a in args):
                positional = positional[1:]  # the sed script itself
            files.extend(os.path.join(where, a) for a in positional if "*" not in a and "?" not in a)
        elif name in _SHELL_SEARCHERS:
            if name == "find":
                # find's paths come before its first expression.
                args = args[: next((i for i, a in enumerate(args) if a.startswith(("-", "(", "!"))), len(args))]
            positional = [a for a in args if not a.startswith("-")]
            if name in ("rg", "grep", "ag", "ack"):
                if not positional:
                    continue
                pattern = pattern if pattern is not None else positional[0]
                positional = positional[1:]
            elif pattern is None:
                pattern = ""
            scopes.extend(os.path.join(where, a) for a in positional if "*" not in a)
            if not positional:
                scopes.append(where or ".")
    return files[:MAX_EXPLORE_PATHS], pattern, scopes[:MAX_EXPLORE_PATHS]


def shell_explore(
    agent: str, session_id: str, cwd: str, command: Any, *, tool: Any = None, **fields: Any
) -> Optional[dict[str, Any]]:
    """The files a simple shell command reads, else its search, as one
    `explore` event (the hook renders a single answer)."""
    files, pattern, scopes = shell_reads(command)
    if files:
        return explore_event(agent, session_id, cwd, files, tool=tool, **fields)
    if pattern is not None:
        return explore_event(agent, session_id, cwd, scopes, search=pattern, tool=tool, **fields)
    return None


# Files larger than this, or binary (a NUL in the first BINARY_SNIFF_BYTES),
# are sent as "content unknown" (None): a 30 MB log would blow the hook's time
# budget before the request even left. Must match hivelane.mcp_server.MAX_CONTENT
# (asserted in the tests) so the hook, MCP and watch paths agree.
MAX_CONTENT_BYTES = 256 * 1024
BINARY_SNIFF_BYTES = 8192


def read_text(path: str) -> Optional[str]:
    """A file's text, or None when it is missing, binary, oversized or not
    UTF-8. Never reads more than MAX_CONTENT_BYTES + 1 bytes.

    open() rather than pathlib: pathlib is a measurable slice of the hook's
    cold start. Newlines are normalised as text-mode reading would.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_CONTENT_BYTES + 1)
    except (OSError, ValueError):
        return None
    if len(raw) > MAX_CONTENT_BYTES or b"\0" in raw[:BINARY_SNIFF_BYTES]:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


# A shell command is sent up to this long (a heredoc can be huge); its
# targets are parsed from the whole of it first.
MAX_COMMAND_CHARS = 4000
MAX_CALL_ID_CHARS = 128


def shell_event(
    agent: str,
    kind: str,
    session_id: str,
    cwd: str,
    command: Any,
    *,
    tool: Any = None,
    call_id: Any = None,
    directory: Any = None,
    **fields: Any,
) -> Optional[dict[str, Any]]:
    """A `pre_shell` / `post_shell` event for one shell tool call, or None
    when there is no command or hivelane.shell_parse knows it is read-only
    (`ls`, `git status`, ...), so the commands agents run most cost no
    daemon round trip. `directory` is where the command runs when the agent
    says (relative to cwd); likely write targets go in `files`.

    shell_parse is imported here, not at module level: only shell tool
    calls pay for it."""
    if not isinstance(command, str) or not command.strip():
        return None
    from hivelane import shell_parse

    run_dir = absolute(directory, cwd) if isinstance(directory, str) and directory else cwd
    targets, read_only = shell_parse.analyze(command, run_dir)
    if read_only:
        return None
    ident = call_id if isinstance(call_id, str) and call_id else None
    return make_event(
        agent, kind, session_id, cwd,
        command=command[:MAX_COMMAND_CHARS],
        files=targets if kind == "pre_shell" else None,
        tool=tool if isinstance(tool, str) else None,
        call_id=ident[:MAX_CALL_ID_CHARS] if ident else None,
        **fields,
    )


def absolute(path: str, cwd: str) -> str:
    """`path` made absolute against the agent's cwd, normalised."""
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def ack_decision(ack: Any) -> str:
    """The decision an ack really carries; anything malformed is allow."""
    if not isinstance(ack, dict):
        return "allow"
    decision = ack.get("decision", "allow")
    if decision not in DECISIONS:
        return "allow"
    if not isinstance(ack.get("others", []), list):
        return "allow"
    return decision


def strictest(results: list[tuple[dict[str, Any], Any]]) -> Optional[tuple[dict[str, Any], Any]]:
    """Of (event, ack) pairs, the first with the strictest decision."""
    best: Optional[tuple[dict[str, Any], Any]] = None
    best_rank = -1
    for pair in results:
        rank = STRICTNESS[ack_decision(pair[1])]
        if rank > best_rank:
            best, best_rank = pair, rank
    return best


# A block stops the edit; a warn lets it through, so they must not read alike.
CALL_TO_ACTION = {
    "block": "wait, or pick another file",
    "warn": "check with them before you overlap",
}
# What a block says when its own message could not be built: a block is never
# rendered as an allow, even from a malformed ack.
GENERIC_BLOCK = "a teammate's agent is already working in this file, " + CALL_TO_ACTION["block"]


def _queue_position(ack: dict[str, Any]) -> int:
    position = ack.get("queue_position")
    if isinstance(position, bool) or not isinstance(position, int) or position < 0:
        return 0
    return position


# Text from the room (a teammate's prompt, the relay's reason) reaches the
# local model's context. Room members are semi-trusted at best, so it is capped,
# flattened to one printable line and, for the free-form prompt, quoted as the
# teammate's words rather than anything Hivelane says.
MAX_PROMPT_CHARS = 100
MAX_REASON_CHARS = 400
MAX_NAME_CHARS = 60
# Characters a model-suggested shell command may carry unquoted.
_SAFE_PATH_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_./\\:@+=,%~"
)
_UNQUOTABLE_PATH_CHARS = frozenset('"`$!')


def clean_text(value: Any, limit: int) -> str:
    """One printable line of at most `limit` characters: control, format and
    line-break characters become spaces, backticks and double quotes become
    single quotes (so the text cannot open a code span or close our quotes),
    runs of whitespace collapse."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = text[: limit * 4]
    chars = []
    for ch in text:
        if ch in "`\"":
            ch = "'"
        elif not ch.isprintable():
            ch = " "
        chars.append(ch)
    text = " ".join("".join(chars).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


# Model-visible context the daemon attaches to an ack (a teammate's
# negotiation request or its answer, see hivelane/negotiate.py): room text,
# so flattened and capped like a reason.
MAX_CONTEXT_CHARS = 1500


# What a turn_end answer may add to the chat. Codex spills hook text over about
# 2,500 tokens to a file and shows the model a cut preview, Claude Code does the
# same past 10,000 characters: half a task is worse than a shorter one.
MAX_CONTINUE_CHARS = 8000


def ack_continue(ack: Any) -> str:
    """What a turn_end ack asks the agent to do next, or "" to let it stop.
    Anything malformed reads as "": an agent is never kept running by a
    broken answer.

    Unlike clean_text this keeps line breaks (a task is several paragraphs)
    but nothing else unprintable: some of it was written by teammates."""
    text = ack.get("continue_with") if isinstance(ack, dict) else None
    if not isinstance(text, str):
        return ""
    cut = len(text) > MAX_CONTINUE_CHARS
    text = text[: MAX_CONTINUE_CHARS - 1] if cut else text
    text = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text).strip()
    return text + "\u2026" if cut and text else text


# Starts every continuation: the agent and the person can see where it came
# from, and an agent that sends it through its prompt hook as well can tell it
# from something the person typed.
CONTINUE_PREFIX = "Hivelane autopilot: "


def continue_prompt(ack: Any) -> str:
    """ack_continue as the agent's next prompt, or ""."""
    text = ack_continue(ack)
    return text if not text or text.startswith(CONTINUE_PREFIX) else CONTINUE_PREFIX + text


def ack_context(ack: Any) -> str:
    """The ack's `context` as one clean line, or "" (none, or a malformed ack)."""
    if not isinstance(ack, dict):
        return ""
    value = ack.get("context")
    if not isinstance(value, str) or not value.strip():
        return ""
    return clean_text(value, MAX_CONTEXT_CHARS)


# How the line starts that tells an agent its repo is coordinated. The section
# in the repo's agent instructions (hivelane/agent_docs.py) names these words.
STATUS_ON = "Hivelane is on"
STATUS_STARTING = f"{STATUS_ON} for this repo (starting up)"


def ack_status(ack: Any) -> str:
    """The ack's `status` as one clean line, or ""."""
    value = ack.get("status") if isinstance(ack, dict) else None
    return clean_text(value, MAX_REASON_CHARS) if isinstance(value, str) else ""


def shell_path(path: str) -> Optional[str]:
    """`path` as one shell word for a suggested command, or None when it
    cannot be quoted safely for both sh and cmd."""
    if not path or any(not ch.isprintable() for ch in path):
        return None
    if all(ch in _SAFE_PATH_CHARS for ch in path):
        return path
    if any(ch in _UNQUOTABLE_PATH_CHARS for ch in path):
        return None
    return f'"{path}"'


# Said (by the daemon) to an agent that waited in line and may go now: "check
# with them first" would send it back to the end of the line.
YOUR_TURN = "it's your turn"
# An edit whose file changed while it waited for its turn (hook_fast.wait_turn).
STALE_SCOPE = "stale"


def can_wait_turn(ack: Any) -> bool:
    """A block that ends by itself: the agent is in the file's wait queue. A
    file reserved by a room task has no line (hivelane.daemon says the same)."""
    return ack_decision(ack) == "block" and bool(_queue_position(ack)) and ack.get("scope") != "task"


def ack_message(ack: dict[str, Any], decision: str, fallback_path: Optional[str]) -> str:
    """Human sentence naming who is in this file and what to do about it.

    The relay's reason is authoritative for the who-did-what clause because it
    distinguishes a peer who actually edited the file from one who has only
    declared intent, composing that here would misreport the second case.
    A block then says where the agent stands in the file's wait queue, what
    the relay suggests doing meanwhile (or the generic advice), and how to
    wait for its turn from a shell; a warn adds the relay's suggestion.
    Everything taken from the ack is coerced to text and sanitised.
    """
    others = ack.get("others") or []
    if not isinstance(others, list):
        others = []
    named_raw = ack.get("file_path") or fallback_path
    named = clean_text(named_raw, MAX_REASON_CHARS) if named_raw else ""
    path = named or "this file"
    detail = clean_text(ack.get("reason"), MAX_REASON_CHARS) or f"a teammate's agent is already working in {path}"
    if len(others) > 1:
        extra = len(others) - 1
        detail += f" (and {extra} other{'s' if extra > 1 else ''})"

    suggestion = clean_text(ack.get("suggestion"), MAX_REASON_CHARS) if isinstance(ack.get("suggestion"), str) else ""
    if decision == "block" and ack.get("scope") == STALE_SCOPE:
        steps = ["read it again, then make your edit"]
    elif decision == "block":
        steps = []
        position = _queue_position(ack)
        if position:
            steps.append(f"you're #{position} in line")
        steps.append(suggestion or CALL_TO_ACTION["block"])
        word = shell_path(named_raw) if isinstance(named_raw, str) else None
        # A file reserved by a room task has no line to wait in.
        if word and ack.get("scope") != "task":
            steps.append(f"run `hivelane wait {word}` to wait your turn")
    elif YOUR_TURN in detail:
        steps = [suggestion] if suggestion else []
    elif ack.get("scope") in ("symbol", "lines") and "safe to proceed" in detail:
        # A teammate in another function (or other lines) of the file: the
        # relay already says to go ahead, and "check with them" would only
        # make the agent stop and ask.
        steps = [suggestion] if suggestion else []
    else:
        steps = [CALL_TO_ACTION.get(decision, CALL_TO_ACTION["warn"])]
        if suggestion:
            steps.append(suggestion)
    message = f"{detail}, {'; '.join(steps)}" if steps else detail
    first = others[0] if others else None
    if isinstance(first, dict) and first.get("prompt"):
        prompt = clean_text(first["prompt"], MAX_PROMPT_CHARS)
        if prompt:
            message += f" (their task, in the teammate's own words: \"{prompt}\")"
    return message


SAFE = "safe to proceed"


def is_safe(ack: Any) -> bool:
    """A warn that only says a teammate is elsewhere in the same file."""
    return (
        ack_decision(ack) == "warn"
        and ack.get("scope") in ("symbol", "lines")
        and isinstance(ack.get("reason"), str)
        and SAFE in ack["reason"]
    )


def agent_message(ack: dict[str, Any], decision: str, fallback_path: Optional[str]) -> str:
    """What the agent reads of a block or warn. The model pays for every word
    here again on each later step, so a warn that asks nothing of it is one
    short line, and none at all once it was told ("" = say nothing); the
    person's card keeps the details. Blocks and real warnings are the full
    ack_message, as is anything a local note was added to."""
    if not is_safe(ack):
        prefix = "Hivelane: " if decision == "block" else "Hivelane warning: "
        return prefix + ack_message(ack, decision, fallback_path)
    note = clean_text(ack["reason"].partition(SAFE)[2], MAX_REASON_CHARS).lstrip("; ")
    if ack.get("told"):
        return f"Hivelane: {note}" if note else ""
    others = ack.get("others")
    first = others[0] if isinstance(others, list) and others and isinstance(others[0], dict) else {}
    who = clean_text(first.get("user_id"), MAX_NAME_CHARS) or "a teammate"
    names = first.get("symbols")
    where = clean_text(names[0], MAX_NAME_CHARS) if isinstance(names, list) and names else ""
    if not where or where.startswith("h:"):  # an encrypted room's hashed name
        where = "another part"
    # "Safe" is said of the teammate's own edit; a note may well ask for care.
    return f"Hivelane: {who}'s agent is in {where} of this file" + (f"; {note}" if note else f", {SAFE}")


# The card's first line: the Hivelane mark, then what happened.
CARD_MARK = "\u2b21 Hivelane"
CARD_TITLE = {"block": "held", "warn": "overlap"}


def ack_card(ack: dict[str, Any], decision: str, fallback_path: Optional[str]) -> str:
    """The short card a person sees in the agent's chat for a held or
    overlapping edit (dashboard v3's "bee inside agent apps"): the mark, the
    state and the file, who is in it, and what to do. Three lines at most;
    everything from the ack is sanitised like ack_message's text. The agent
    itself still reads ack_message: this is for the human watching."""
    named_raw = ack.get("file_path") or fallback_path
    path = clean_text(named_raw, MAX_REASON_CHARS) if named_raw else "this file"
    reason = clean_text(ack.get("reason"), MAX_REASON_CHARS) or f"a teammate's agent is already working in {path}"
    lines = [f"{CARD_MARK} \u00b7 {CARD_TITLE.get(decision, 'overlap')} \u00b7 {path}", f"  {reason}"]
    suggestion = clean_text(ack.get("suggestion"), MAX_REASON_CHARS) if isinstance(ack.get("suggestion"), str) else ""
    extras: list[str] = []
    if decision == "block":
        position = _queue_position(ack)
        if position:
            extras.append(f"#{position} in line")
        if suggestion:
            extras.append(suggestion)
        word = shell_path(named_raw) if isinstance(named_raw, str) else None
        if word and ack.get("scope") != "task":
            extras.append(f"hivelane wait {word}")
    elif suggestion:
        extras.append(suggestion)
    if extras:
        lines.append("  " + " \u00b7 ".join(extras))
    return "\n".join(lines)


# --- the adapter object ----------------------------------------------------------

USER_SCOPE = "user"
PROJECT_SCOPE = "project"

# How long an installed hook may wait, as a flag of its own command (read by
# hivelane.cli), so that it always comes with that entry's timeout.
HOLD_FLAG = " --hold "

# How long an agent that finished its turn waits in the hook for more work.
# Waiting costs no tokens and nothing can wake a session that went idle, but a
# message the person types meanwhile waits as well, so it is kept short.
TURN_END_HOLD = 25
# The hook's own timeout: the wait, hook_fast.TURN_END_GRACE and a slow start.
# An answer that comes after the agent killed the hook is lost.
TURN_END_TIMEOUT = TURN_END_HOLD + 10
TURN_END_STATUS = "Hivelane: looking for the next task (Esc to stop)"


def turn_end_hook(command: str) -> dict[str, Any]:
    """The end-of-turn entry for agents with Claude-Code-shaped hook configs."""
    return {
        "type": "command",
        "command": f"{command}{HOLD_FLAG}{TURN_END_HOLD}",
        "timeout": TURN_END_TIMEOUT,
        "statusMessage": TURN_END_STATUS,
    }


class Adapter:
    """Base for every adapter; subclasses fill in the class attributes and the
    normalize/render pair. Instantiated once per module as `ADAPTER`."""

    id: str = ""
    label: str = ""
    executables: tuple[str, ...] = ()
    config_dirs: tuple[str, ...] = ()  # relative to the home directory
    capabilities: dict[str, bool] = {"can_block": False, "has_intent": False, "has_post_edit": False}
    # Event kinds whose hook output can carry model-visible context (an ack's
    # `context`, e.g. a teammate's negotiation request). The daemon only hands
    # context to these; anything else keeps it for `hivelane status`.
    context_events: tuple[str, ...] = ()

    @property
    def hook_command(self) -> str:
        """The command install writes (see hook_install.hook_command_for)."""
        from hivelane.adapters import hook_install

        return hook_install.hook_command_for(self.id)

    def detect(self) -> Any:
        """The hivelane.detect.DetectedAgent for this agent, or None."""
        from hivelane import detect

        return detect.detect(detect.get_agent(self.id))

    def normalize(self, payload: Any) -> list[dict[str, Any]]:
        raise NotImplementedError

    def render(self, event: dict[str, Any], ack: Any) -> HookOutput:
        raise NotImplementedError

    def render_notice(self, event: dict[str, Any], message: str) -> HookOutput:
        return PROCEED

    def passthrough(self, payload: Any) -> str:
        """What to print when nothing else was rendered ("" = nothing). For
        agents (Cursor) whose permission hooks need some well-formed answer."""
        return ""

    def settings_path(self, scope: str, root: Any = None) -> Path:
        raise NotImplementedError

    def install(self, scope: str, root: Any = None) -> list[str]:
        raise NotImplementedError

    def uninstall(self, scope: str, root: Any = None) -> list[str]:
        raise NotImplementedError

    def is_installed(self, scope: str, root: Any = None) -> bool:
        raise NotImplementedError

    # The end-of-turn hook is apart from the others (hivelane/turn_end_hooks.py):
    # only autopilot needs it, and only the person who turned that on. So it is
    # never part of install / is_installed, and it only ever goes into the
    # user's own settings: a project file may be committed for a whole team, and
    # with an entry in both, one stop would ask, and could claim, twice.

    # Whether `hivelane up` and `hook install` add it without being asked.
    turn_end_always: bool = False

    def turn_end_settings(self) -> dict[str, list[dict[str, Any]]]:
        """The end-of-turn hook in the agent's config format; {} = it has none."""
        return {}

    def turn_end_state(self) -> str:
        """"" (not installed), "old" (install_turn_end would change it) or "ok"."""
        return ""

    def install_turn_end(self) -> list[str]:
        """Add or upgrade the entry in the user's settings; the events changed."""
        return []

    def uninstall_turn_end(self) -> list[str]:
        """Remove that entry alone; the events changed."""
        return []


class JsonHooksAdapter(Adapter):
    """An agent whose hooks live in a Claude-Code-shaped JSON file under
    `<root>/<config_subpath>` (project) or `~/<config_subpath>` (user)."""

    config_subpath: tuple[str, ...] = ()

    def hook_settings(self) -> dict[str, list[dict[str, Any]]]:
        raise NotImplementedError

    def settings_path(self, scope: str, root: Any = None) -> Path:
        from pathlib import Path

        if scope == USER_SCOPE:
            from hivelane import detect

            base = detect.home()
        elif root is None:
            raise ValueError("a project-scope settings path needs the project root")
        else:
            base = Path(root)
        return base.joinpath(*self.config_subpath)

    def writable_settings_path(self, scope: str, root: Any = None) -> Path:
        """settings_path, refusing (SettingsError) a project file that is a
        symlink or leads outside the project: a cloned repo must not steer
        hivelane's writes to a file elsewhere on the machine."""
        path = self.settings_path(scope, root)
        if scope != USER_SCOPE:
            from hivelane.adapters import hook_install

            hook_install.check_inside_root(root, path)
        return path

    def settings_for(self, scope: str) -> dict[str, list[dict[str, Any]]]:
        """hook_settings as installed in `scope`."""
        return self.hook_settings()

    def install(self, scope: str, root: Any = None) -> list[str]:
        from hivelane.adapters import hook_install

        return hook_install.install_json_hooks(self.writable_settings_path(scope, root), self.settings_for(scope))

    def uninstall(self, scope: str, root: Any = None) -> list[str]:
        from hivelane.adapters import hook_install

        return hook_install.uninstall_json_hooks(self.writable_settings_path(scope, root))

    def is_installed(self, scope: str, root: Any = None) -> bool:
        from hivelane.adapters import hook_install

        return hook_install.json_hooks_installed(self.settings_path(scope, root), tuple(self.hook_settings()))

    def turn_end_state(self) -> str:
        from hivelane.adapters import hook_install

        wanted = self.turn_end_settings()
        try:
            settings = hook_install.load_settings(self.settings_path(USER_SCOPE))
            if not wanted or not hook_install.has_hivelane_hooks(settings, tuple(wanted)):
                return ""
            return "old" if hook_install.merge_hooks(settings, wanted) else "ok"
        except (hook_install.SettingsError, OSError):
            return ""

    def install_turn_end(self) -> list[str]:
        from hivelane.adapters import hook_install

        wanted = self.turn_end_settings()
        return hook_install.install_json_hooks(self.settings_path(USER_SCOPE), wanted) if wanted else []

    def uninstall_turn_end(self) -> list[str]:
        from hivelane.adapters import hook_install

        return hook_install.uninstall_json_hooks(self.settings_path(USER_SCOPE), tuple(self.turn_end_settings()))
