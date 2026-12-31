"""Google Gemini CLI hook adapter.

Schema per https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/reference.md
and docs/reference/tools.md in the same repo, fetched 2026-10-04. What the docs
say, and what this module relies on:

- Hooks live in `settings.json` under `hooks`: `~/.gemini/settings.json` (user)
  or `<repo>/.gemini/settings.json` (project), with the same
  `{"hooks": {Event: [{matcher, hooks: [{type: "command", command, timeout}]}]}}`
  shape as Claude Code, except `timeout` is in milliseconds (default 60000).
  For tool events the matcher is a regex on the tool name.
- Events used: BeforeAgent (`prompt`), BeforeTool and AfterTool (`tool_name`,
  `tool_input`). Every payload carries `session_id`, `cwd`, `hook_event_name`,
  `transcript_path`, `timestamp`.
- File edits go through `write_file` (`file_path`, `content`) and `replace`
  (`file_path`, `old_string`, `new_string`). Shell commands go through
  `run_shell_command` (`command`, `description`, `dir_path`, `is_background`;
  docs/reference/tools.md): they become `pre_shell` / `post_shell`
  (hivelane/shell_watch.py), paired by the command text (no call id is
  documented).
- BeforeTool can block: exit 0 with stdout JSON `{"decision": "deny",
  "reason": ..., "systemMessage": ...}` (reason goes to the model,
  systemMessage to the terminal), or exit 2 with the reason on stderr. A
  `systemMessage` alone decides nothing, which is how a warn is rendered.
  Limitation: that message is user-visible only, so unlike Claude Code and
  Codex (`additionalContext`) the Gemini model itself never hears of a warn.
- settings.json may carry comments (Gemini CLI accepts them): hivelane reads
  such a file but refuses to rewrite it, printing the entries to add by hand.
- AfterTool with `tool_response.error` set (a failed `replace`) is not an
  edit and posts nothing.
- AfterAgent (`prompt`, `prompt_response`, `stop_hook_active`) fires once per
  turn, after the final response, and becomes `turn_end`
  (https://geminicli.com/docs/hooks/reference/, fetched 2026-12-24). Exit 0
  with `{"decision": "deny", "reason": ...}` sends the reason to the agent "as
  a new prompt"; `deny` here rejects the end of the turn, it is no permission
  answer. `continue: false` and `clearContext` are never used: the first ends
  the session, the second wipes the person's conversation.
- Read from Gemini CLI's source the same day (packages/core/src/core/client.ts
  and hooks/hookRunner.ts), not promised by the docs: AfterAgent carries no
  word on how the turn ended. A cancelled turn normally never gets here, but
  one that failed does, with "[no response text]" when the model said nothing.
  And a continued turn fires BeforeAgent again with our reason as its
  `prompt`, which is why base.CONTINUE_PREFIX exists.
- From the same source: `stop_hook_active` is true only until the continued
  turn uses a tool, since the tool's result starts a call without it. It says
  "just continued", never "not continued before", so it cannot be what ends a
  loop: autopilot's own limits are. And a command hook is killed by its
  timeout alone, not by the person pressing Esc, hence the short wait.

Hence: can_block True, has_intent True, has_post_edit True.
"""

from __future__ import annotations

from hivelane import hook_json
from hivelane.adapters import base

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

AGENT = "gemini-cli"
HOOK_COMMAND = "hivelane hook gemini-cli"

EDIT_TOOLS: tuple[str, ...] = ("write_file", "replace")
EDIT_MATCHER = "^(" + "|".join(EDIT_TOOLS) + ")$"
SHELL_TOOLS: tuple[str, ...] = ("run_shell_command",)
SHELL_MATCHER = "^(" + "|".join(SHELL_TOOLS) + ")$"

# Reads and searches, for shared exploration memory (hivelane/exploration.py).
# AfterTool's hookSpecificOutput.additionalContext is appended to the tool
# result for the model, so a note never needs a decision.
READ_TOOLS: tuple[str, ...] = ("read_file", "read_many_files")
SEARCH_TOOLS: tuple[str, ...] = ("glob", "grep_search", "search_file_content", "list_directory")
EXPLORE_TOOLS: tuple[str, ...] = READ_TOOLS + SEARCH_TOOLS
EXPLORE_MATCHER = "^(" + "|".join(EXPLORE_TOOLS) + ")$"

# Milliseconds, per the Gemini CLI docs.
PRE_TOOL_TIMEOUT_MS = 5000
OTHER_TIMEOUT_MS = 10000

# Whether an install adds the AfterAgent entry for everyone. Only when asked:
# see hivelane/turn_end_hooks.py.
TURN_END_HOOK = False
# Shorter than base.TURN_END_HOLD: Esc does not end a hook here, so a person
# may have to sit the wait out, and work claimed meanwhile would go to an agent
# they already stopped. The timeout leaves the usual room on top.
TURN_END_HOLD = 10
TURN_END_TIMEOUT_MS = (TURN_END_HOLD + base.TURN_END_TIMEOUT - base.TURN_END_HOLD) * 1000
# What Gemini CLI reports for a turn in which the model said nothing.
NO_RESPONSE = "[no response text]"


def hook_settings(command: str = HOOK_COMMAND) -> dict[str, list[dict[str, Any]]]:
    """The hooks block hivelane merges into `.gemini/settings.json`."""

    def entry(timeout: int) -> dict[str, Any]:
        return {"type": "command", "name": "hivelane", "command": command, "timeout": timeout}

    return {
        "BeforeAgent": [{"hooks": [entry(OTHER_TIMEOUT_MS)]}],
        "BeforeTool": [
            {"matcher": EDIT_MATCHER, "hooks": [entry(PRE_TOOL_TIMEOUT_MS)]},
            {"matcher": SHELL_MATCHER, "hooks": [entry(PRE_TOOL_TIMEOUT_MS)]},
        ],
        "AfterTool": [
            {"matcher": EDIT_MATCHER, "hooks": [entry(OTHER_TIMEOUT_MS)]},
            {"matcher": SHELL_MATCHER, "hooks": [entry(OTHER_TIMEOUT_MS)]},
            {"matcher": EXPLORE_MATCHER, "hooks": [entry(PRE_TOOL_TIMEOUT_MS)]},
        ],
    }


def turn_end_settings(command: str = HOOK_COMMAND) -> dict[str, list[dict[str, Any]]]:
    """The end-of-turn entry. Not base.turn_end_hook: Gemini CLI counts the
    timeout in milliseconds, where base's 35 would kill the hook at once."""
    return {
        "AfterAgent": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "name": "hivelane",
                        "command": f"{command}{base.HOLD_FLAG}{TURN_END_HOLD}",
                        "timeout": TURN_END_TIMEOUT_MS,
                    }
                ]
            }
        ]
    }


def _explore_event(session_id: str, cwd: str, tool: Any, tool_input: Any, response: Any) -> Any:
    if not isinstance(tool_input, dict):
        return None
    if isinstance(response, dict) and response.get("error"):
        return None
    if tool == "read_file":
        return base.explore_event(AGENT, session_id, cwd, tool_input.get("file_path"), tool=tool)
    if tool == "read_many_files":
        # Include globs, not paths: recorded as a search over the cwd.
        include = tool_input.get("include")
        globs = " ".join(i for i in include if isinstance(i, str)) if isinstance(include, list) else ""
        return base.explore_event(AGENT, session_id, cwd, [], search=globs, tool=tool)
    scope = tool_input.get("dir_path")
    pattern = tool_input.get("pattern")
    return base.explore_event(
        AGENT,
        session_id,
        cwd,
        scope if isinstance(scope, str) and scope else [],
        search=pattern if isinstance(pattern, str) else "",
        tool=tool,
    )


def _turn_end(payload: dict[str, Any], session_id: str, cwd: str) -> list[dict[str, Any]]:
    """The turn_end event, or [] for a turn that did not finish with an
    answer: a failed or cut-off turn is the person's to look at, and must not
    be sent back to work."""
    response = payload.get("prompt_response")
    if not isinstance(response, str) or not response.strip() or response.strip() == NO_RESPONSE:
        return []
    # Anything but a plain false counts as already continuing: the careful
    # reading, since that is what limits a loop.
    event = base.turn_end_event(AGENT, session_id, cwd, payload.get("stop_hook_active") is not False)
    return [event] if event is not None else []


def normalize_payload(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    event_name = payload.get("hook_event_name")
    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")

    if event_name == "BeforeAgent":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return []
        ours = True if prompt.startswith(base.CONTINUE_PREFIX) else None
        return [base.make_event(AGENT, "intent", session_id, cwd, prompt=prompt, stop_active=ours)]

    if event_name == "AfterAgent":
        return _turn_end(payload, session_id, cwd)

    if event_name not in ("BeforeTool", "AfterTool"):
        return []
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if tool in SHELL_TOOLS and isinstance(tool_input, dict):
        kind = "pre_shell" if event_name == "BeforeTool" else "post_shell"
        event = base.shell_event(
            AGENT,
            kind,
            session_id,
            cwd,
            tool_input.get("command"),
            tool=tool,
            call_id=payload.get("tool_use_id"),
            directory=tool_input.get("dir_path"),
        )
        return [event] if event is not None else []
    if tool in EXPLORE_TOOLS:
        if event_name != "AfterTool":
            return []
        event = _explore_event(session_id, cwd, tool, payload.get("tool_input"), payload.get("tool_response"))
        return [event] if event is not None else []
    if tool not in EDIT_TOOLS:
        return []
    if not isinstance(tool_input, dict):
        return []
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path:
        return []
    path = base.absolute(path, cwd)
    if event_name == "BeforeTool":
        hints = base.string_hints(tool_input) if tool == "replace" else None
        return [
            base.make_event(
                AGENT,
                "pre_edit",
                session_id,
                cwd,
                file_path=path,
                tool=tool,
                old_content=base.read_text(path),
                edit_hints=hints,
            )
        ]
    response = payload.get("tool_response")
    if isinstance(response, dict) and response.get("error"):
        return []  # the tool failed (say, old_string not found): nothing was edited
    return [
        base.make_event(
            AGENT, "post_edit", session_id, cwd, file_path=path, tool=tool, new_content=base.read_text(path)
        )
    ]


# Gemini CLI documents hookSpecificOutput.additionalContext on BeforeAgent
# ("appended to the prompt for this turn") and AfterTool ("appended to the
# tool result"), not on BeforeTool: context goes out on intent and post_edit.
CONTEXT_HOOK_EVENTS = {"intent": "BeforeAgent", "post_edit": "AfterTool"}


def render_context(kind: Any, context: str, status: str = "") -> str:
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


def render_continue(ack: Any) -> str:
    """A turn_end answer: the next prompt, or "" to let the agent stop."""
    text = base.continue_prompt(ack)
    return hook_json.dumps({"decision": "deny", "reason": text}) if text else ""


def render_ack(event: dict[str, Any], ack: Any) -> str:
    if event.get("kind") == "turn_end":
        return render_continue(ack)
    if event.get("kind") == "explore":
        note = base.context_note(ack)
        if not note:
            return ""
        return hook_json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "AfterTool",
                    "additionalContext": f"Hivelane shared notes: {note}",
                }
            }
        )
    if event.get("kind") not in base.DECIDING_KINDS:
        return render_context(event.get("kind"), base.ack_context(ack), base.ack_status(ack))
    decision = base.ack_decision(ack)
    if decision == "allow":
        return ""
    message = base.ack_message(ack, decision, event.get("file_path"))
    if decision == "block":
        return hook_json.dumps(
            {"decision": "deny", "reason": f"Hivelane: {message}", "systemMessage": f"Hivelane: {message}"}
        )
    # warn: no decision at all, so Gemini's own confirmation flow still runs.
    return hook_json.dumps({"systemMessage": f"Hivelane warning: {message}"})


class GeminiCliAdapter(base.JsonHooksAdapter):
    id = AGENT
    label = "Gemini CLI"
    executables = ("gemini",)
    config_dirs = (".gemini",)
    capabilities = {"can_block": True, "has_intent": True, "has_post_edit": True}
    context_events = ("intent", "post_edit")
    config_subpath = (".gemini", "settings.json")
    turn_end_always = TURN_END_HOOK

    def hook_settings(self) -> dict[str, list[dict[str, Any]]]:
        return hook_settings(self.hook_command)

    def turn_end_settings(self) -> dict[str, list[dict[str, Any]]]:
        return turn_end_settings(self.hook_command)

    def normalize(self, payload: Any) -> list[dict[str, Any]]:
        try:
            return normalize_payload(payload)
        except Exception:  # noqa: BLE001 - fail open
            return []

    def render(self, event: dict[str, Any], ack: Any) -> base.HookOutput:
        try:
            return base.HookOutput(render_ack(event, ack))
        except Exception:  # noqa: BLE001
            if event.get("kind") in base.DECIDING_KINDS and base.ack_decision(ack) == "block":
                return base.HookOutput(render_ack(event, {"decision": "block", "reason": base.GENERIC_BLOCK}))
            return base.PROCEED

    def render_notice(self, event: dict[str, Any], message: str) -> base.HookOutput:
        if event.get("kind") not in ("intent", "pre_edit", "pre_shell"):
            return base.PROCEED
        return base.HookOutput(hook_json.dumps({"systemMessage": message}))


ADAPTER = GeminiCliAdapter()
