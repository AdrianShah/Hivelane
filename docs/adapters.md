# Writing an agent adapter

An adapter teaches Hivelane one coding agent's hooks. The agent runs
`hivelane hook <id>` before and after its own actions. The adapter turns the
agent's native hook payload into Hivelane events, and turns the daemon's
allow / warn / block answer back into whatever that agent expects to read.

Hivelane ships adapters for Claude Code (`claude-code`), Codex (`codex`),
Cursor (`cursor`) and Gemini CLI (`gemini-cli`). Each one is a single module
in `hivelane/adapters/`, and a shared conformance suite runs every module
against the same contract. This page walks through that contract and a
complete example.

## Before you start

You need an agent that can run a command **before a file edit**, with the file
path in its input. That is what lets Hivelane check an edit before it lands.
The agent's hook documentation should also tell you:

- where hooks are configured, per user and per project;
- what the hook receives (almost always JSON on stdin) for a prompt, a
  pre-edit and a post-edit event;
- how a hook tells the agent to go ahead, to show the user a message, or to
  deny the action (an exit code, a field in JSON on stdout, or both).

If the agent has no hooks at all, it can still join a room without an
adapter, observe-only: `hivelane run -- <command>` wraps it with a file
watcher, `hivelane watch` watches a directory, and `hivelane mcp` serves the
same checks as MCP tools. See [the CLI reference](cli.md#hivelane-run). An
[adapter request](https://github.com/AdrianShah/Hivelane/issues/new?template=adapter_request.yml)
issue is the place to collect the facts above if you want someone else to
write the adapter.

## How a hook call flows

```text
agent ──stdin JSON──► hivelane hook <id>
                        │ adapter.normalize(payload) -> [event, ...]
                        │ POST each event to the daemon on 127.0.0.1:4600
                        │ the strictest ack wins (block > warn > allow)
                        │ adapter.render(event, ack) -> HookOutput
agent ◄─stdout + exit──┘
```

1. The agent starts `hivelane hook <id>` as a new process and writes its
   payload to stdin.
2. `hivelane/hook_fast.py` loads only your module and calls
   `normalize(payload)`. Each event it returns is posted to the local daemon,
   which asks the relay (for a `pre_edit`) and answers with an ack:
   `{"decision": "allow" | "warn" | "block", "reason", "file_path", "others",
   "queue_position", "suggestion"}`. `base.ack_message` turns it into the
   sentence every built-in adapter shows: who is in the file, the agent's
   place in the file's wait queue, the relay's suggestion, and, on a block,
   "run `hivelane wait <file>` to wait your turn".
3. When one call yields several events (a patch that touches three files),
   every one is checked and the strictest ack decides.
4. `render(event, ack)` returns what to print and the exit status. Only exit
   codes 0 and 2 are passed through; anything else becomes 0.
5. If the daemon cannot be reached, `render_notice(event, message)` produces a
   one-off notice (at most once every ten minutes) and the edit goes ahead.
6. If nothing was printed, `passthrough(payload)` may print an explicit
   "carry on" for agents that read empty output as a refusal.

## The contract

The authoritative statement is the docstring at the top of
[`hivelane/adapters/base.py`](../hivelane/adapters/base.py), which holds what an
adapter needs while a hook runs. Reading, merging and writing the agents'
settings files is in
[`hivelane/adapters/hook_install.py`](../hivelane/adapters/hook_install.py).
In short:

| Member | What it must do |
|--------|-----------------|
| `id` | The agent id, as in `hivelane hook <id>`. Must be one of the protocol's `AgentKind` values. |
| `label` | Human name, shown by `hivelane up` and `hivelane doctor`. |
| `executables`, `config_dirs` | How `hivelane.detect` spots the agent: commands on PATH, directories under the home directory. |
| `capabilities` | `{"can_block", "has_intent", "has_post_edit"}`, each a bool. `can_block` means a pre-edit hook can stop the edit. |
| `normalize(payload) -> list[dict]` | Native payload to event dicts with every key in `base.EVENT_FIELDS`. `[]` for anything Hivelane does not care about or cannot parse. **Never raises.** |
| `render(event, ack) -> HookOutput` | The ack as stdout text and an exit code. Only a `pre_edit` or `pre_shell` may decide anything. A `turn_end` ack may carry work: render `base.continue_prompt(ack)` in the agent's own "carry on" form, print nothing when it is empty, and never make it a permission decision. Anything that is not a well-formed warn or block reads as allow. A block is never rendered as an allow, and a warn never auto-approves. **Never raises.** |
| `render_notice(event, message) -> HookOutput` | A user-visible notice that decides nothing (the daemon is offline). Defaults to printing nothing. |
| `passthrough(payload) -> str` | What to print when nothing else was. Defaults to `""`. |
| `context_events` | The event kinds whose output can carry model-visible context (an ack's `context`: a teammate's [negotiation](negotiation.md) request, or the answer to one). The daemon only attaches context to these kinds. Render it with the agent's own mechanism (`additionalContext`, `agent_message`, ...) and `base.ack_context(ack)`, and never as an approval. Defaults to `()`: the agent sees requests only in `hivelane status`. |
| `settings_path(scope, root)` | The hook config file for `"user"` scope (`root` ignored) or `"project"` scope under `root`. |
| `turn_end_settings()` | The end-of-turn hook in the agent's config format, when the agent has one that autopilot can use. Defaults to `{}`. It is kept apart from the hooks `install` writes: `install_turn_end`, `uninstall_turn_end` and `turn_end_state` handle it, in the user's own settings only, because an agent with it in two files would ask for work twice and could be given two tasks. |
| `install` / `uninstall` / `is_installed` | Idempotent and marker-based: Hivelane's entries are found by `hivelane hook` in their command, everything else in the file is left alone, and a file that does not parse raises `hook_install.SettingsError` and is never overwritten. |

The event dict fields:

| Field | Meaning |
|-------|---------|
| `kind` | `intent` (a prompt), `pre_edit`, `post_edit`, `plan`, `pre_shell` / `post_shell` around a shell command, or `turn_end` when the agent has finished and is about to go idle (`base.turn_end_event`). |
| `agent` | Your adapter's id. |
| `session_id`, `cwd` | The agent's session and working directory. Paths are keyed on the repo root found from `cwd`. |
| `prompt` | For `intent`: the user's prompt. |
| `file_path` | For edits: an absolute, normalized path. |
| `old_content` / `new_content` | The file before a `pre_edit` / after a `post_edit`, read from disk (`base.read_text`), so the daemon can work out which lines and functions change. |
| `tool` | The agent's tool name, for display. |
| `command`, `call_id` | For `pre_shell` / `post_shell`: the command line (capped) and the agent's id for the tool call, which pairs the two (`files` holds the likely write targets). |
| `stop_active` | For `turn_end`: the agent only ran on because a hook told it to. On an `intent`: the prompt is such a continuation, not something the person typed. |
| `hold` | Seconds the hook can wait for an answer, from the installed command's `--hold`. `hook_fast` sets it; leave it out. |
| `edit_hints` | Optional, for string-replacement edits: `[{"old", "new"}]` (`base.string_hints`), so the daemon can predict the touched lines before the edit happens. |
| `summary`, `files`, `symbols` | For `plan`: the plan text and the candidate files and symbols in it (`base.plan_event` fills these in). |
| `steps`, `plan_partial` | For `plan`: the plan's steps as `[{"content", "status"[, "id"]}]` (status `pending`, `in_progress`, `completed`, `removed`; build them with `base.plan_steps` / `base.plan_step`), which the daemon mirrors as [room tasks](tasks.md#agent-plans). `plan_partial: true` when they update single steps rather than list the whole plan. |

`base.make_event(agent, kind, session_id, cwd, **fields)` builds a dict with
every field present, and `base.ack_decision`, `base.ack_message` and
`base.strictest` do the ack handling every adapter needs.

### Two rules that override everything else

**Fail open.** Hivelane must never stop an agent because Hivelane itself went
wrong. A payload you do not understand normalizes to `[]`, an ack you do not
understand renders as allow, and any exception in `normalize` or `render`
becomes "do nothing". Wrap both in `try`/`except Exception`, as every
shipped adapter does.

**Stay on the fast path.** The agent starts the hook around every single edit,
so your module is imported on every file write. It may import only the
standard library's cheap modules (`os`, `sys`), `hivelane.hook_json` for JSON,
and `hivelane.adapters.base`. No pydantic, no `json`, `re`, `typing` or
`pathlib` at module level; use `TYPE_CHECKING = False` for type-only imports.
Install-time code can import whatever it needs inside the function, starting
with `hivelane.adapters.hook_install`: never import that one at module level.
`hivelane/tests/test_adapter_hook_path.py` runs every registered adapter in a
subprocess and fails if it, or anything heavier, shows up in `sys.modules`.

### Claude Code and Codex at the end of a turn

Both run `Stop` and take `{"decision": "block", "reason": "..."}` as "carry on
with this". The daemon being down, slow or answering nonsense lets the agent
stop, without a notice, and a stop never starts a daemon. Not asked for work:

- subagents (`SubagentStop` only closes their lane, as before);
- an interrupted turn: Claude Code documents that `Stop` does not run for one,
  Codex has a separate `Interrupt` event. When the agent ends the hook while it
  waits, the daemon notices and stops looking for work;
- a session in plan mode, or a Claude Code session whose own subagents or
  workflows are still running;
- a payload with `cursor_version` or `status` in the Claude Code adapter.
  Cursor also runs the hooks in `.claude/settings.json`, and has its own
  adapter. This is based on Cursor's documentation, not on a captured payload.

Claude Code ends the turn anyway after 8 continuations in a row without a tool
call.

### Gemini CLI and Cursor at the end of a turn

Both follow the same rules as Claude Code and Codex above, in their own words:

- Gemini CLI runs `AfterAgent` and takes `{"decision": "deny", "reason":
  "..."}` as "carry on with this". It rejects the end of the turn and approves
  nothing. The payload does not say how the turn ended, so a turn without an
  answer (empty, or `[no response text]`) is not asked for work. A turn that
  failed after some text cannot be told from a finished one. Its timeout is in
  milliseconds. `stop_hook_active` goes back to false once a continued turn has
  used a tool, so it is no brake on its own; autopilot's limits are. Esc does
  not end a running hook, so this one waits 10 s, not 25.
- Cursor runs `stop` and submits `{"followup_message": "..."}` as the next
  message. `stop` also fires for turns the person interrupted and turns that
  failed, so only `status: "completed"` is asked for work. This is for the
  desktop app. The terminal agent probably ignores the output of `stop`; that
  is unverified.
- Gemini CLI runs its prompt hook for a continuation as well, and Cursor may.
  Such an `intent` starts with `base.CONTINUE_PREFIX` and gets `stop_active`,
  so it does not pass for something the person typed.

### Reads and searches (optional)

For [shared exploration memory](exploration.md), an adapter may also turn its
agent's read and search tools into `explore` events with
`base.explore_event(agent, session_id, cwd, paths, search=pattern_or_None,
tool=...)`, and render the ack's note (`base.context_note(ack)`, already
sanitised and capped) through the agent's model-visible context field. An
explore ack never carries a decision: never render it as a permission, a
deny or an exit status. Agents that read through the shell can use
`base.shell_reads(command)` (Codex does).

## When an agent finishes its turn

All four agents have a hook that runs when the agent finishes, and its answer
can send the agent on instead of letting it go idle. This is what each one
supports, read on 2026-12-24. **Nothing here has been tried on a running agent
yet.** Each fact is marked:

- **documented**: the agent's own documentation says so;
- **source**: read from the agent's public source on its main branch, which
  may differ from the released version;
- **unverified**: not stated anywhere official, or only reported by users.

| | Claude Code | Codex | Gemini CLI | Cursor (desktop app) |
|---|---|---|---|---|
| Event | `Stop` | `Stop` | `AfterAgent` | `stop` |
| Says it was already continued | `stop_hook_active` | `stop_hook_active` | `stop_hook_active` | `loop_count`, from 0 |
| Agent's last message | `last_assistant_message` | `last_assistant_message`, may be null | `prompt_response` | not sent |
| Answer that continues it | `{"decision": "block", "reason": "..."}` | `{"decision": "block", "reason": "..."}` | `{"decision": "deny", "reason": "..."}` | `{"followup_message": "..."}` |
| Same with exit code 2 | yes, text on stderr | yes, text on stderr | yes, text on stderr | not described for `stop` |
| Limit on continuing | 8 in a row, counted again from 0 after a tool call | none documented | none documented | 5 per script |
| Changing that limit | `CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`, 0 = none | | | `loop_limit` on the hook, `null` = none |
| Default hook timeout | 600 s | 600 s | 60000 **ms** | "platform default", no number |
| Longest timeout allowed | not stated | not stated | not stated | not stated |
| Context at session start | `SessionStart`: `additionalContext` or plain text | `SessionStart`: `additionalContext` or plain text | `SessionStart`: `additionalContext` | `sessionStart`: `additional_context` |

Everything in the table is **documented**:
[Claude Code hooks](https://code.claude.com/docs/en/hooks#stop) and
[its environment variables](https://code.claude.com/docs/en/env-vars),
[Codex hooks](https://learn.chatgpt.com/docs/hooks),
[Gemini CLI hooks](https://geminicli.com/docs/hooks/reference/) and
[Cursor hooks](https://cursor.com/docs/hooks). The last link now redirects to
the Grok Build documentation, which describes the same `.cursor/hooks.json`.

### Interrupting a hook that waits

No agent documents what happens when the person interrupts while the
end-of-turn hook is still running, so treat all of this as **unverified** until
someone has tried it:

- **Claude Code**: `Stop` does not run for a turn the person interrupted; a
  separate `Interrupt` event does, from v2.1.335 (documented). Whether `Esc`
  ends a `Stop` hook that is already waiting is not stated.
- **Codex**: has an `Interrupt` event too (documented). The hook's process group is
  killed when its run is dropped
  ([source](https://github.com/openai/codex/blob/main/codex-rs/hooks/src/engine/command_runner.rs)),
  which suggests that an interrupt ends the wait.
- **Gemini CLI**: waits for hooks before going on (documented). The cancel signal is
  not passed to the `AfterAgent` hook
  ([source](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/core/client.ts)),
  which suggests that the person may have to sit out the wait.
- **Cursor**: `stop` also runs for an aborted turn, with `status: "aborted"`
  (documented). Only continue when `status` is `completed`.

### Things that are easy to miss

- **Cursor's terminal is different.** Its
  [terminal documentation](https://docs.grok.com/build/features/hooks) reads
  `.cursor/hooks.json` too, but lets only `PreToolUse` and `UserPromptSubmit`
  decide anything and ignores what other events print, so apparently `Stop`
  too. It sends `sessionId` and `hookEventName`, and needs `/hooks-trust`.
  So a follow-up is documented for the desktop app only. That page gives
  `Stop` 600 seconds by default. Users of the older `cursor-agent` have
  [reported `stop` not running at all](https://forum.cursor.com/t/169059)
  (unverified).
- **Cursor also runs Claude Code's hooks** from `.claude/settings.json`,
  project and user, unless the person turned that off. There
  `decision: "block"` continues the agent and there is no loop limit
  ([documented](https://docs.grok.com/build/agents-window/reference/third-party-hooks)).
  With both sets of hooks installed, both run at the end of a turn. Which
  fields the Claude-style hook receives is not documented (unverified).
- **Codex skips a new or changed hook** until the person trusts it in `/hooks`
  (documented). It rejects plain text from a `Stop` hook: print JSON or nothing.
- **Codex has no limit we could find**: its turn loop goes on for as long as the
  hook asks ([source](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/turn.rs)).
  An adapter has to bring its own.
- **Gemini CLI runs `BeforeAgent` again** for the continuation, with the hook's
  own text as the prompt, stops after 100 rounds, and appears to forget
  `stop_hook_active` once a continued turn uses a tool
  ([source](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/core/client.ts)).
  Do not take that prompt for something the person typed.
- **Gemini CLI has been replaced by Antigravity** for unpaid and Google One
  users, according to its own site. Antigravity's
  [`Stop` hook](https://antigravity.google/docs/hooks) uses another answer
  (`"decision": "continue"`) and a 30 second default timeout (documented).
  Hivelane has no adapter for it.
- **Claude Code can be woken when idle.** A command hook with
  `asyncRewake: true` runs in the background, and exit code 2 wakes the idle
  session with its stderr
  ([documented](https://code.claude.com/docs/en/hooks#run-hooks-in-the-background)).
  That avoids holding the turn open while waiting. Codex says the opposite of
  its background hooks: they never start a turn (documented).

### Try it on your own agent

`scripts/stop_hook_lab.py` makes a throwaway project whose stop hook asks the
agent to go on a few times, optionally waiting first, and logs every call:

```bash
python scripts/stop_hook_lab.py setup claude-code --times 3
python scripts/stop_hook_lab.py setup codex --times 1 --wait 120
python scripts/stop_hook_lab.py setup cursor --claude-style
python scripts/stop_hook_lab.py report <the folder setup printed>
```

`setup` prints the command to run; you start the agent yourself. The report
says how often the agent went on, how long it accepted waiting, whether the
hook was cut short and which fields it received. The lab writes only inside
its own temporary folder and leaves your agent settings alone.
`dry-run <agent>` does the same with sample payloads and no agent. When a run
settles something marked unverified, update this section with the agent's version.

## Worked example

Suppose an agent called "Example Agent" (command `example`, config under
`~/.example/`) documents hooks like this:

- Hooks live in `.example/hooks.json`, in the same
  `{"hooks": {Event: [{"matcher", "hooks": [{"type", "command", "timeout"}]}]}}`
  shape Claude Code uses, so the shared JSON helpers can install them.
- `BeforePrompt` receives `{"event", "session", "cwd", "prompt"}`.
- `BeforeEdit` and `AfterEdit` receive `{"event", "session", "cwd", "tool",
  "path", "find", "replace"}`, where `path` may be relative to `cwd`.
- A `BeforeEdit` hook denies the edit by printing `{"decision": "deny",
  "reason": "..."}` (the reason reaches both the user and the model), and
  shows the user a message without deciding anything with
  `{"message": "..."}`.

### 1. The module

`hivelane/adapters/example.py`:

```python
"""Example Agent hook adapter.

Schema per <link to the agent's hook docs> (fetched YYYY-MM-DD). What the docs
say, and what this module relies on: [summarize the events, fields and
response format you depend on, so the next person can check them against a
newer version of the docs.]
"""

from __future__ import annotations

import os

from hivelane import hook_json
from hivelane.adapters import base

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

AGENT = "example"
HOOK_COMMAND = "hivelane hook example"
EDIT_MATCHER = "edit_file|write_file"


def hook_settings(command: str = HOOK_COMMAND) -> dict[str, list[dict[str, Any]]]:
    def entry(timeout: int) -> dict[str, Any]:
        return {"type": "command", "command": command, "timeout": timeout}

    return {
        "BeforePrompt": [{"hooks": [entry(10)]}],
        # Short: the agent waits on this one before every edit.
        "BeforeEdit": [{"matcher": EDIT_MATCHER, "hooks": [entry(5)]}],
        "AfterEdit": [{"matcher": EDIT_MATCHER, "hooks": [entry(10)]}],
    }


def normalize_payload(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    event = payload.get("event")
    session = str(payload.get("session") or "")
    cwd = str(payload.get("cwd") or "")

    if event == "BeforePrompt":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return []
        return [base.make_event(AGENT, "intent", session, cwd, prompt=prompt)]

    if event not in ("BeforeEdit", "AfterEdit"):
        return []
    path = payload.get("path")
    if not isinstance(path, str) or not path:
        return []
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    path = os.path.normpath(path)
    tool = payload.get("tool") if isinstance(payload.get("tool"), str) else None

    if event == "BeforeEdit":
        hints = base.string_hints(payload, old_key="find", new_key="replace")
        return [
            base.make_event(
                AGENT,
                "pre_edit",
                session,
                cwd,
                file_path=path,
                tool=tool,
                old_content=base.read_text(path),
                edit_hints=hints,
            )
        ]
    return [
        base.make_event(AGENT, "post_edit", session, cwd, file_path=path, tool=tool, new_content=base.read_text(path))
    ]


def render_ack(event: dict[str, Any], ack: Any) -> str:
    if event.get("kind") != "pre_edit":
        return ""
    decision = base.ack_decision(ack)
    if decision == "allow":
        return ""
    message = base.ack_message(ack, decision, event.get("file_path"))
    if decision == "block":
        return hook_json.dumps({"decision": "deny", "reason": f"Hivelane: {message}"})
    # A warn shows the message and decides nothing, so the agent's own
    # approval flow still runs.
    return hook_json.dumps({"message": f"Hivelane warning: {message}"})


class ExampleAdapter(base.JsonHooksAdapter):
    id = AGENT
    label = "Example Agent"
    executables = ("example",)
    config_dirs = (".example",)
    capabilities = {"can_block": True, "has_intent": True, "has_post_edit": True}
    config_subpath = (".example", "hooks.json")

    def hook_settings(self) -> dict[str, list[dict[str, Any]]]:
        return hook_settings(HOOK_COMMAND)

    def normalize(self, payload: Any) -> list[dict[str, Any]]:
        try:
            return normalize_payload(payload)
        except Exception:  # noqa: BLE001 - fail open
            return []

    def render(self, event: dict[str, Any], ack: Any) -> base.HookOutput:
        try:
            return base.HookOutput(render_ack(event, ack))
        except Exception:  # noqa: BLE001 - fail open
            return base.PROCEED

    def render_notice(self, event: dict[str, Any], message: str) -> base.HookOutput:
        if event.get("kind") not in ("intent", "pre_edit"):
            return base.PROCEED
        return base.HookOutput(hook_json.dumps({"message": message}))


ADAPTER = ExampleAdapter()
```

Adapt the shape to the agent rather than the agent to the shape:

- An agent that blocks by exit status returns `base.HookOutput(text, 2)` for
  a block (see `claude_code.py`).
- An agent whose config is not Claude-Code-shaped JSON subclasses
  `base.Adapter` and implements `settings_path`, `install`, `uninstall` and
  `is_installed` itself, keeping the same marker and never-overwrite rules
  with the helpers in `hook_install.py` (see `cursor.py`, whose `hooks.json` is
  a flat list per event).
- An agent that cannot deny an edit sets `can_block` to `False` and renders a
  block as a clearly worded warning.
- One native call that edits several files returns one `pre_edit` per file
  (see `codex.py`, which parses `apply_patch`).
- An agent that reads empty output from a permission hook as "deny" needs a
  `passthrough` that prints an explicit allow (see `cursor.py`).
- An agent that exposes its plan or todo list can return
  `base.plan_event(...)` from the matching hook (see `claude_code.py`).
- An agent with a shell tool hooks it before and after (PreToolUse and
  PostToolUse, or the agent's equivalent) and returns
  `base.shell_event(AGENT, "pre_shell" | "post_shell", session, cwd, command,
  tool=..., call_id=..., directory=...)`. It parses the command with
  `hivelane.shell_parse` (lazily imported, so edits never pay for it),
  returns `None` for a read-only command, and never reads the command's
  output. `render` treats a `pre_shell` like a `pre_edit`
  (`base.DECIDING_KINDS`); the daemon decides whether it warns or blocks
  (see [Shell commands](conflict-detection.md#shell-commands)).

### 2. Register it

- Add `"example": "hivelane.adapters.example"` to `REGISTRY` in
  `hivelane/adapters/__init__.py`.
- Add an `AgentSpec` to `KNOWN_AGENTS` in `hivelane/detect.py`, with
  `adapter=registry_adapter("example")` and the same `label`, `executables` and
  `config_dirs` as the module (the conformance suite checks they agree).
  `hivelane up` then installs the hooks whenever it detects the agent.
- If the id is new to the protocol, add it to `AgentKind` (and
  `AGENT_KINDS`) in `hivelane/protocol.py` and `server/models.py`, and to the
  agent union in `frontend/src/types.ts`, then run
  `python protocol/generate.py`. A relay that predates the new id rejects
  joins and activity carrying it, so the relay has to be upgraded before
  clients start sending it; see [Versioning](protocol.md#versioning).

### 3. Golden fixtures

The conformance suite (`hivelane/tests/test_adapter_conformance.py`) runs
every registered adapter against JSON fixtures in
`hivelane/tests/fixtures/adapters/<id>/`. Each fixture holds a captured payload
and the events `normalize` must produce:

```json
{"payload": {"event": "BeforeEdit", "session": "e1", "cwd": "{tmp}", "tool": "edit_file",
             "path": "room.py", "find": "    pass", "replace": "    return 1"},
 "expect": [{"kind": "pre_edit", "session_id": "e1", "file_path": "{tmp}/room.py",
             "tool": "edit_file", "old_content": "def room():\n    pass\n"}]}
```

- `{tmp}` is replaced with a temporary directory that contains `room.py`
  (`def room():\n    pass\n`), so file reads are real.
- `expect` lists the events in order. Only the keys you list are compared
  (paths after normalization). `session_id` is compared against the payload's
  own `session_id` field unless you list it, which you must when the agent
  names its session something else, as Example Agent does.
- An empty `expect` means the payload must be ignored.

Seven fixtures are required, and you can add more (Codex has
`pre_edit_multi.json`):

| Fixture | Payload |
|---------|---------|
| `prompt.json` | A prompt submission: one `intent` event. |
| `pre_edit.json` | An edit about to happen to `{tmp}/room.py`: one `pre_edit` event. The render tests use it. |
| `post_edit.json` | The same edit after it happened: one `post_edit` event. |
| `irrelevant_tool.json` | A hook Hivelane ignores (a read-only shell command such as `ls`, a file read): `[]`. |
| `malformed.json` | A payload with a broken field (a numeric path, a missing tool input): `[]`. |
| `pre_shell.json` | A shell command about to run that writes files: one `pre_shell` event, its likely write targets in `files` (absolute). |
| `post_shell.json` | The same command after it ran: one `post_shell` event. |
| `turn_end.json` | Optional, for agents with an end-of-turn hook: a finished turn, one `turn_end` event. |

Use real payloads captured from the agent whenever you can (run the agent
with a hook that copies stdin to a file), with anything private removed. The
fixture is the evidence that the adapter matches what the agent really sends.

### 4. Run the suite

```bash
pytest -q hivelane/tests/test_adapter_conformance.py hivelane/tests/test_adapter_hook_path.py
pytest -q                     # then everything
```

Without writing a single adapter-specific test, the suite checks that:

- the module, the registry and `hivelane.detect` agree, and every required
  fixture exists;
- `normalize` produces exactly the fixture's events, each one valid against
  the daemon's `NormalizedEvent` model, and returns `[]` for garbage input
  (`None`, numbers, strings, another agent's payload);
- `render` prints nothing for allow, prints a warn that names the peer without
  approving or denying (for a `pre_shell` too), never decides on a
  `post_shell`, and never puts the command's output in an event, denies a block when `can_block` is set (and never
  approves it otherwise), renders the daemon's real `EventAck` the same as a
  plain dict, and reads every malformed ack as allow;
- only `pre_edit` events decide anything, and `render_notice` never denies or
  approves;
- install is idempotent, keeps unrelated hooks and settings, refuses to touch
  a file it cannot parse, and uninstall restores the file exactly, in both
  user and project scope; `hivelane hook install|uninstall <id>` works end to
  end;
- `hivelane hook <id>` runs in a subprocess without importing anything from
  the daemon stack or the slow parts of the standard library, and produces
  the right output for allow, block and daemon-offline.

The render checks recognise a deny as exit status 2, `"decision": "block"`
or `"deny"`, `"permission": "deny"`, or
`"hookSpecificOutput": {"permissionDecision": "deny"}`, and an approval as
`"decision": "approve"` or `"permissionDecision": "allow"`. If your agent
spells either one differently, teach `_denies` and `_approves` in
`test_adapter_conformance.py` the new shape in the same pull request;
otherwise the suite cannot see your adapter's decisions and fails.

Add tests of your own for anything agent-specific, such as a patch format,
next to the others in `hivelane/tests/`.

### 5. Try it for real

```bash
hivelane hook install example          # writes .example/hooks.json in this repo
```

`scripts/bench_hook.py` times one hook invocation from a cold start
(`--stop` times the end of a turn, `--shell` a shell command's pre-hook, with the daemon's snapshot when
combined with `--relay`). It builds Claude Code and Codex edit payloads today; add your agent's pre-edit
payload to its `payload()` function and run it with `--agent example` to
confirm the new module costs no more than the others.

Then run the agent in two checkouts joined to the same room, edit the same
function from both, and watch the second edit get blocked. Add the agent to
the README's list and to `docs/cli.md` in the same pull request.

Issues labelled
[`good first adapter`](https://github.com/AdrianShah/Hivelane/labels/good%20first%20adapter)
are agents people have asked for.
