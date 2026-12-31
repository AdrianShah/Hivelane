"""OpenAI Codex CLI hook adapter.

Schema per https://developers.openai.com/codex/hooks (308 → https://learn.chatgpt.com/docs/hooks),
fetched 2026-10-04. What the docs say, and what this module relies on:

- Hooks live in `~/.codex/hooks.json` / `~/.codex/config.toml` (user) or
  `<repo>/.codex/hooks.json` / `<repo>/.codex/config.toml` (project; loaded only
  once the project's `.codex/` layer is trusted). hooks.json has the same
  `{"hooks": {Event: [{matcher, hooks: [{type: "command", command, timeout}]}]}}`
  shape as Claude Code's settings.json, so install writes `.codex/hooks.json`
  (JSON, merged with the shared logic) and never touches config.toml. Codex
  asks the user to review/trust new or changed hooks (`/hooks`) before they run.
- Events used: UserPromptSubmit (`prompt`; matcher ignored), PreToolUse and
  PostToolUse (`tool_name`, `tool_input`; matcher is a regex on tool_name).
  Every payload carries `session_id`, `cwd`, `hook_event_name`.
- File edits go through the `apply_patch` tool; `tool_input.command` holds the
  patch text (`*** Begin Patch` / `*** Add File:` / `*** Update File:` /
  `*** Delete File:` / `*** Move to:`). One patch can touch several files, so
  normalize returns one event per file.
- Shell commands run as `Bash` (unified exec, `exec_command`, matches as
  `Bash` too) with the command line in `tool_input.command`, and every
  PreToolUse / PostToolUse carries `tool_use_id`. They become `pre_shell` /
  `post_shell` (hivelane/shell_watch.py); `tool_response` is never read.
  The matcher also accepts `Edit` / `Write` as aliases for apply_patch.
- PreToolUse can block: exit 2 + stderr, or JSON
  `hookSpecificOutput.permissionDecision = "deny"` with
  `permissionDecisionReason`. `permissionDecision: "allow"` exists too (used
  for input rewriting), so a warn must not emit it. `additionalContext`
  (model-visible) and top-level `systemMessage` (UI notice) are supported on
  PreToolUse, PostToolUse and UserPromptSubmit.

- Stop (matcher ignored; `stop_hook_active`, `permission_mode`; fetched
  2026-12-24) runs when a turn ends. Its stdout must be JSON or empty, and
  `{"decision": "block", "reason": ...}` does not refuse anything: Codex goes
  on with `reason` as a new prompt. Subagents have SubagentStop, which is not
  used, and an interrupted turn has Interrupt (that Stop then does not run is
  implied by that, not stated). Hook text over about 2,500
  tokens is replaced by a preview (base.MAX_CONTINUE_CHARS).

Hence: can_block True, has_intent True, has_post_edit True, and the JSON
response contract is the same as Claude Code's.
"""

from __future__ import annotations

from hivelane import hook_json
from hivelane.adapters import base

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Optional

AGENT = "codex"
HOOK_COMMAND = "hivelane hook codex"

PATCH_TOOL = "apply_patch"
EDIT_TOOLS: tuple[str, ...] = (PATCH_TOOL, "Edit", "Write")
EDIT_MATCHER = "^(" + "|".join(EDIT_TOOLS) + ")$"
# Codex's plan tool. Its arguments are the whole step list; PostToolUse turns
# it into a plan event whose steps become room tasks. Codex documents hooks
# per tool name, but whether it runs them for update_plan is not confirmed:
# if it does not, this matcher simply never fires.
PLAN_TOOL = "update_plan"
SHELL_TOOLS: tuple[str, ...] = ("Bash",)
SHELL_MATCHER = "^(" + "|".join(SHELL_TOOLS) + ")$"
POST_MATCHER = "^(" + "|".join((*EDIT_TOOLS, PLAN_TOOL, *SHELL_TOOLS)) + ")$"

# Codex also reads and searches through the shell: a read-only command's
# PostToolUse yields an `explore` event for simple reads (cat, sed -n, rg, ...;
# base.shell_reads), for shared exploration memory (hivelane/exploration.py).
SHELL_TOOL = SHELL_TOOLS[0]

PRE_TOOL_TIMEOUT = 5
OTHER_TIMEOUT = 10

# Whether an install adds the Stop entry for everyone. Only when asked: see
# hivelane/turn_end_hooks.py.
TURN_END_HOOK = False

# Header prefixes in Codex's patch format that name a file.
PATCH_FILE_HEADERS: tuple[str, ...] = (
    "*** Add File:",
    "*** Update File:",
    "*** Delete File:",
    "*** Move to:",
)


def hook_settings(command: str = HOOK_COMMAND) -> dict[str, list[dict[str, Any]]]:
    """The hooks block hivelane merges into `.codex/hooks.json`."""
    return {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}]}],
        "PreToolUse": [
            {
                "matcher": EDIT_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": PRE_TOOL_TIMEOUT}],
            },
            {
                "matcher": SHELL_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": PRE_TOOL_TIMEOUT}],
            },
        ],
        "PostToolUse": [
            {
                "matcher": POST_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}],
            },
        ],
    }


def patch_paths(patch: str) -> list[str]:
    """Every file a Codex patch touches, in order, without duplicates."""
    paths: list[str] = []
    for line in patch.splitlines():
        # Headers only at column 0: hunk lines start with " ", "-", "+" or
        # "@@", so a context line that merely contains header text (docs
        # about the patch format, say) never names a file.
        if not line.startswith("*** "):
            continue
        stripped = line.rstrip()
        for header in PATCH_FILE_HEADERS:
            if stripped.startswith(header):
                path = stripped[len(header) :].strip()
                if path and path not in paths:
                    paths.append(path)
                break
    return paths


NEWLINE = chr(10)


def patch_hints(patch: str) -> dict[str, list[dict[str, str]]]:
    """Per updated file, the old/new text of each change in a Codex patch:
    each run of removed lines (with the lines added in its place), or, for a
    pure insertion, the hunk's context lines."""
    out: dict[str, list[dict[str, str]]] = {}
    current: Optional[list[dict[str, str]]] = None
    context: list[str] = []
    removed: list[str] = []
    added: list[str] = []

    def flush_run() -> None:
        if current is not None and (removed or added):
            old = removed or context[-3:]
            if old and len(current) < base.MAX_HINTS:
                current.append({"old": NEWLINE.join(old), "new": NEWLINE.join(added)})
        removed.clear()
        added.clear()

    for line in patch.splitlines():
        if line.startswith("*** "):
            stripped = line.rstrip()
            if stripped.startswith(("*** Move to:", "*** End of File")):
                # Still the same file's section: its hunks follow the Move
                # header, and End of File only marks the last hunk's end.
                continue
            flush_run()
            context.clear()
            current = None
            if stripped.startswith("*** Update File:"):
                path = stripped[len("*** Update File:") :].strip()
                current = out.setdefault(path, []) if path else None
            continue
        if current is None:
            continue
        if line.startswith("@@"):
            flush_run()
            context.clear()
        elif line.startswith("-"):
            if added and not removed:
                flush_run()
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
        else:
            flush_run()
            context.append(line[1:] if line.startswith(" ") else line)
    flush_run()
    return {path: hints for path, hints in out.items() if hints}


def _edit_hints(tool_input: dict[str, Any], cwd: str) -> dict[str, list[dict[str, str]]]:
    """Absolute path -> edit hints for a Codex Edit or apply_patch call."""
    command = tool_input.get("command")
    patches = (
        [command]
        if isinstance(command, str)
        else [c for c in command if isinstance(c, str)]
        if isinstance(command, list)
        else []
    )
    hints: dict[str, list[dict[str, str]]] = {}
    for patch in patches:
        for path, found in patch_hints(patch).items():
            hints.setdefault(_absolute(path, cwd), []).extend(found)
    if not hints:
        value = tool_input.get("file_path") or tool_input.get("path")
        replaced = base.string_hints(tool_input)
        if isinstance(value, str) and value and replaced:
            hints[_absolute(value, cwd)] = replaced
    return hints


_absolute = base.absolute


def _tool_paths(tool_input: dict[str, Any], cwd: str) -> list[str]:
    raw: list[str] = []
    command = tool_input.get("command")
    if isinstance(command, str):
        raw = patch_paths(command)
    elif isinstance(command, list):  # argv form: ["apply_patch", "<patch>"]
        for part in command:
            if isinstance(part, str):
                raw.extend(p for p in patch_paths(part) if p not in raw)
    if not raw:
        for key in ("file_path", "path"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                raw = [value]
                break
    out: list[str] = []
    for path in raw:
        full = _absolute(path, cwd)
        if full not in out:
            out.append(full)
    return out


def _plan_event(session_id: str, cwd: str, tool_input: dict[str, Any]) -> Optional[dict[str, Any]]:
    """update_plan's {"plan": [{"step", "status"}], "explanation"}: the whole
    plan each time, like Claude Code's TodoWrite."""
    steps = base.plan_steps(tool_input.get("plan"), content_key="step")
    summary = "\n".join("- " + s["content"] for s in steps if s["status"] != "completed")
    return base.plan_event(AGENT, session_id, cwd, summary, tool=PLAN_TOOL, steps=steps)


def _shell_explore(session_id: str, cwd: str, tool_input: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The files a read-only shell command read, else its search (one event:
    the hook renders a single answer)."""
    workdir = tool_input.get("workdir")
    where = workdir if isinstance(workdir, str) and workdir else cwd
    return base.shell_explore(AGENT, session_id, where, tool_input.get("command"), tool=SHELL_TOOL)


def normalize_payload(payload: Any) -> list[dict[str, Any]]:
    """Codex hook stdin payload -> NormalizedEvent-shaped dicts ([] = ignore)."""
    if not isinstance(payload, dict):
        return []
    event_name = payload.get("hook_event_name")
    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")

    if event_name == "UserPromptSubmit":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return []
        # A continuation "acts as a new user prompt"; the docs do not say
        # whether it also runs this hook. If so, the person did not type it.
        ours = True if prompt.startswith(base.CONTINUE_PREFIX) else None
        return [base.make_event(AGENT, "intent", session_id, cwd, prompt=prompt, stop_active=ours)]

    if event_name == "Stop":
        # In plan mode it may not build anything: nothing to hand it.
        if payload.get("permission_mode") == "plan":
            return []
        ended = base.turn_end_event(AGENT, session_id, cwd, payload.get("stop_hook_active"))
        return [ended] if ended is not None else []

    if event_name not in ("PreToolUse", "PostToolUse"):
        return []
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if tool == PLAN_TOOL and isinstance(tool_input, dict):
        if event_name != "PostToolUse":
            return []
        event = _plan_event(session_id, cwd, tool_input)
        return [event] if event is not None else []
    if tool in SHELL_TOOLS:
        if not isinstance(tool_input, dict):
            return []
        command = tool_input.get("command")
        if isinstance(command, list):  # argv form
            command = " ".join(c for c in command if isinstance(c, str))
        kind = "pre_shell" if event_name == "PreToolUse" else "post_shell"
        shell = base.shell_event(
            AGENT,
            kind,
            session_id,
            cwd,
            command,
            tool=tool,
            call_id=payload.get("tool_use_id"),
            directory=tool_input.get("workdir"),
        )
        # A read-only command (no shell event) may be a read or a search for
        # shared exploration. explore goes first: on a tie the first event's
        # answer is the one rendered (base.strictest).
        explore = _shell_explore(session_id, cwd, tool_input) if kind == "post_shell" else None
        return [e for e in (explore, shell) if e is not None]
    if tool not in EDIT_TOOLS:
        return []
    if not isinstance(tool_input, dict):
        return []

    events: list[dict[str, Any]] = []
    hints = _edit_hints(tool_input, cwd) if event_name == "PreToolUse" else {}
    for path in _tool_paths(tool_input, cwd):
        if event_name == "PreToolUse":
            fields = {"old_content": base.read_text(path), "edit_hints": hints.get(path)}
            kind = "pre_edit"
        else:
            fields = {"new_content": base.read_text(path)}
            kind = "post_edit"
        events.append(base.make_event(AGENT, kind, session_id, cwd, file_path=path, tool=tool, **fields))
    return events


def render_ack(event: dict[str, Any], ack: Any) -> str:
    """Stdout for Codex; "" means proceed. Same JSON contract as Claude Code."""
    kind = event.get("kind")
    if kind == "turn_end":
        text = base.continue_prompt(ack)
        return hook_json.dumps({"decision": "block", "reason": text}) if text else ""
    if kind == "explore":
        note = base.context_note(ack)
        if not note:
            return ""
        return hook_json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": f"Hivelane shared notes: {note}",
                }
            }
        )
    context = base.ack_context(ack)
    if kind not in base.DECIDING_KINDS:
        return render_context(kind, context, base.ack_status(ack))
    decision = base.ack_decision(ack)
    if decision == "allow":
        return render_context(kind, context)
    message = " | ".join(m for m in (base.agent_message(ack, decision, event.get("file_path")), context) if m)
    if decision == "block":
        return hook_json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": message,
                }
            }
        )
    person = f"Hivelane: {base.ack_message(ack, decision, event.get('file_path'))}"
    if not message:
        return hook_json.dumps({"systemMessage": person})
    # warn: no permissionDecision, "allow" would skip Codex's own approval flow.
    return hook_json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": message,
            },
            "systemMessage": person,
        }
    )


# additionalContext (model-visible) is documented on UserPromptSubmit,
# PreToolUse and PostToolUse, named by hookEventName as in Claude Code.
CONTEXT_HOOK_EVENTS = {
    "intent": "UserPromptSubmit",
    "pre_edit": "PreToolUse",
    "post_edit": "PostToolUse",
    "plan": "PostToolUse",
}


def render_context(kind: Any, context: str, status: str = "") -> str:
    """Model-visible context alone: no permissionDecision, so nothing is approved."""
    hook_event = CONTEXT_HOOK_EVENTS.get(kind) if isinstance(kind, str) else None
    if not (context or status) or hook_event is None:
        return ""
    answer: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": hook_event,
            "additionalContext": " | ".join(part for part in (status, context) if part),
        }
    }
    if context:  # a status line is only for the agent
        answer["systemMessage"] = "Hivelane: a teammate's agent sent a request (hivelane status)"
    return hook_json.dumps(answer)


NOTICE_EVENT_KINDS: tuple[str, ...] = ("intent", "pre_edit", "pre_shell")


class CodexAdapter(base.JsonHooksAdapter):
    id = AGENT
    label = "Codex"
    executables = ("codex",)
    config_dirs = (".codex",)
    capabilities = {"can_block": True, "has_intent": True, "has_post_edit": True}
    context_events = ("intent", "pre_edit", "post_edit", "plan")
    config_subpath = (".codex", "hooks.json")
    turn_end_always = TURN_END_HOOK

    def hook_settings(self) -> dict[str, list[dict[str, Any]]]:
        return hook_settings(self.hook_command)

    def turn_end_settings(self) -> dict[str, list[dict[str, Any]]]:
        return {"Stop": [{"hooks": [base.turn_end_hook(self.hook_command)]}]}

    def normalize(self, payload: Any) -> list[dict[str, Any]]:
        try:
            return normalize_payload(payload)
        except Exception:  # noqa: BLE001 - fail open on any malformed payload
            return []

    def render(self, event: dict[str, Any], ack: Any) -> base.HookOutput:
        try:
            return base.HookOutput(render_ack(event, ack))
        except Exception:  # noqa: BLE001
            if event.get("kind") in base.DECIDING_KINDS and base.ack_decision(ack) == "block":
                return base.HookOutput(render_ack(event, {"decision": "block", "reason": base.GENERIC_BLOCK}))
            return base.PROCEED

    def render_notice(self, event: dict[str, Any], message: str) -> base.HookOutput:
        if event.get("kind") not in NOTICE_EVENT_KINDS:
            return base.PROCEED
        return base.HookOutput(hook_json.dumps({"systemMessage": message}))


ADAPTER = CodexAdapter()
