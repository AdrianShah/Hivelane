"""Claude Code hook adapter. Schema per https://code.claude.com/docs/en/hooks (fetched 2026-09-28,
the Stop event 2026-12-24).

The translation logic works on plain dicts and imports only the standard
library, because the hook runs as a fresh process on every edit and cannot
afford pydantic's import cost (see hivelane/hook_fast.py). The pydantic-typed
`normalize` / `render_response` wrappers are the reference API the rest of the
package and the tests use; they delegate to the dict functions so the hot path
and the reference can never drift apart.
"""

from __future__ import annotations

from hivelane import hook_json
from hivelane.adapters import base

# Not `from typing import TYPE_CHECKING`: typing itself is a measurable import
# on the hook path. Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Optional

    from hivelane.events import EventAck, NormalizedEvent

AGENT = "claude-code"

EDIT_TOOLS: tuple[str, ...] = ("Edit", "Write", "MultiEdit", "NotebookEdit")
EDIT_MATCHER = "|".join(EDIT_TOOLS)
# PostToolUse for these yields a `plan` event: the agent's todo list / plan.
# TodoWrite sends the whole list each time; TaskCreate / TaskUpdate (the task
# tools newer releases use instead) one step at a time. Their steps become the
# agent's room tasks (hivelane/plan_tasks.py).
STEP_TOOLS: tuple[str, ...] = ("TaskCreate", "TaskUpdate")
PLAN_TOOLS: tuple[str, ...] = ("TodoWrite", "ExitPlanMode", *STEP_TOOLS)
# The shell tool: PreToolUse checks its likely write targets and snapshots
# the tree, PostToolUse reports what changed (hivelane/shell_watch.py).
SHELL_TOOLS: tuple[str, ...] = ("Bash",)
SHELL_MATCHER = "|".join(SHELL_TOOLS)
POST_MATCHER = "|".join(EDIT_TOOLS + PLAN_TOOLS + SHELL_TOOLS)
# The tool that launches a subagent: "Agent" today, "Task" in older releases.
# Its PreToolUse yields a `delegate` event carrying the subagent's task, which
# becomes that subagent's intent on the dashboard.
DELEGATE_TOOLS: tuple[str, ...] = ("Agent", "Task")
DELEGATE_MATCHER = "|".join(DELEGATE_TOOLS)
# Reads and searches: their PreToolUse yields an `explore` event (shared
# exploration memory, hivelane/exploration.py), answered from the daemon's
# memory with, at most, a context note for the agent before it reads.
READ_TOOLS: tuple[str, ...] = ("Read",)
SEARCH_TOOLS: tuple[str, ...] = ("Grep", "Glob")
EXPLORE_TOOLS: tuple[str, ...] = READ_TOOLS + SEARCH_TOOLS
EXPLORE_MATCHER = "|".join(EXPLORE_TOOLS)

PRE_TOOL_TIMEOUT = 5
OTHER_TIMEOUT = 10
# How long a blocked edit waits in the hook for its turn: longer than the
# default 20 s block window, or an edit blocked right after a teammate's would
# give up just before it is let through. And the timeout that goes with it. Claude Code lets the edit through when a hook times out, so the
# timeout leaves room for the first check, the last one and a slow start.
HOLD_SECONDS = 25
HOLD_TIMEOUT = HOLD_SECONDS + 10

# Whether an install adds the Stop entry for everyone. Only when asked: see
# hivelane/turn_end_hooks.py.
TURN_END_HOOK = False

HOOK_COMMAND = "hivelane hook claude-code"
HOOK_MARKER = base.HOOK_MARKER

EVENT_FIELDS = base.EVENT_FIELDS
DECISIONS = base.DECISIONS


def hook_settings(command: str = HOOK_COMMAND, *, hold: bool = False) -> dict[str, list[dict[str, Any]]]:
    """The hooks block hivelane wants merged into a Claude Code settings.json.

    hold: let a blocked edit wait for its turn inside the hook. The flag sits
    in the command, not in some state file, so that it always comes with the
    timeout it needs: Claude Code reads both from one entry, at one time.

    UserPromptSubmit has no matcher support, so the entry omits it. The
    subagent hooks need none either: every subagent type gets its own lane.
    """
    edit_hook: dict[str, Any] = {"type": "command", "command": command, "timeout": PRE_TOOL_TIMEOUT}
    if hold:
        edit_hook = {
            "type": "command",
            "command": f"{command}{base.HOLD_FLAG}{HOLD_SECONDS}",
            "timeout": HOLD_TIMEOUT,
            "statusMessage": "Hivelane: checking who else is in this file",
        }
    return {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}]}],
        "PreToolUse": [
            {
                "matcher": EDIT_MATCHER,
                "hooks": [edit_hook],
            },
            {
                "matcher": DELEGATE_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}],
            },
            {
                "matcher": SHELL_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": PRE_TOOL_TIMEOUT}],
            },
            {
                "matcher": EXPLORE_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": PRE_TOOL_TIMEOUT}],
            },
        ],
        "PostToolUse": [
            {
                "matcher": POST_MATCHER,
                "hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}],
            }
        ],
        "SubagentStart": [{"hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}]}],
        "SubagentStop": [{"hooks": [{"type": "command", "command": command, "timeout": OTHER_TIMEOUT}]}],
    }


def _file_path(tool_input: dict[str, Any], cwd: str = "") -> Optional[str]:
    """The edited path, made absolute against cwd like every other adapter
    (Write/Edit paths are absolute already; NotebookEdit's need not be)."""
    value = tool_input.get("file_path") or tool_input.get("notebook_path")
    return base.absolute(value, cwd) if isinstance(value, str) and value else None


_read = base.read_text


def _edit_hints(tool: Any, tool_input: dict[str, Any]) -> Optional[list[dict[str, str]]]:
    """old/new strings of an Edit / MultiEdit, so the daemon can tell which
    lines (and so which functions) the edit is about to touch."""
    if tool == "Edit":
        return base.string_hints(tool_input)
    if tool == "MultiEdit":
        return base.string_hints(tool_input.get("edits"))
    if tool == "Write":
        return base.write_hints(tool_input.get("content"))
    return None


def _plan_text(tool: Any, tool_input: dict[str, Any]) -> str:
    if tool == "ExitPlanMode":
        plan = tool_input.get("plan")
        return plan if isinstance(plan, str) else ""
    todos = tool_input.get("todos")
    if not isinstance(todos, list):
        return ""
    lines: list[str] = []
    for todo in todos:
        if isinstance(todo, dict) and todo.get("status") != "completed":
            content = todo.get("content")
            if isinstance(content, str) and content.strip():
                lines.append("- " + content.strip())
    return "\n".join(lines)


def _created_task_id(response: Any) -> Any:
    """The id Claude Code gave a TaskCreate'd task: {"task": {"id"}} or
    {"id"} in the tool response, or "#3" / "Task 3" in its text."""
    if isinstance(response, dict):
        task = response.get("task")
        if isinstance(task, dict) and task.get("id") is not None:
            return task.get("id")
        for key in ("id", "taskId", "task_id"):
            if response.get(key) is not None:
                return response.get(key)
        response = response.get("content") or response.get("text") or ""
    if isinstance(response, list):
        response = " ".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in response)
    if isinstance(response, str):
        # No `re` on the hook path: the first run of digits after "#" or "task ".
        lowered = response.lower()
        for marker in ("#", "task "):
            start = lowered.find(marker)
            if start < 0:
                continue
            digits = ""
            for ch in lowered[start + len(marker) :]:
                if not ch.isdigit():
                    break
                digits += ch
            if digits:
                return digits
    return None


def _plan_steps(tool: Any, tool_input: dict[str, Any], response: Any) -> tuple[list[dict[str, str]], bool]:
    """(steps, partial) for a plan tool's room tasks."""
    if tool == "TodoWrite":
        return base.plan_steps(tool_input.get("todos")), False
    if tool == "TaskCreate":
        step = base.plan_step(tool_input.get("subject"), "pending", _created_task_id(response))
        return ([step] if step is not None and step.get("id") and step["content"] else []), True
    if tool == "TaskUpdate":
        ident = tool_input.get("taskId") or tool_input.get("task_id") or tool_input.get("id")
        if ident is None:
            return [], True
        status = tool_input.get("status")
        step = base.plan_step(tool_input.get("subject"), status if isinstance(status, str) else "", ident)
        if step is not None and not isinstance(status, str):
            step["status"] = ""  # renamed only: keep the status it has
        return ([step] if step is not None else []), True
    return [], False


def _event(kind: str, session_id: str, cwd: str, **fields: Any) -> dict[str, Any]:
    return base.make_event(AGENT, kind, session_id, cwd, **fields)


MAX_ID_CHARS = 128


def _subagent(payload: dict[str, Any]) -> dict[str, Any]:
    """subagent_id / subagent_type when the hook fired inside a subagent.

    Claude Code puts `agent_id` on every hook input from a subagent, and
    `agent_type` there or when the whole session runs under `--agent`; only
    an agent_id marks a subagent, so a bare agent_type is ignored."""
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return {}
    agent_type = payload.get("agent_type")
    return {
        "subagent_id": agent_id.strip()[:MAX_ID_CHARS],
        "subagent_type": agent_type.strip()[:MAX_ID_CHARS] if isinstance(agent_type, str) else None,
    }


def _delegate_event(session_id: str, cwd: str, tool: Any, tool_input: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The task handed to a subagent. subagent_type is the type asked for, so
    the daemon can pair the task with the subagent that starts next."""
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    description = tool_input.get("description")
    kind = tool_input.get("subagent_type")
    return _event(
        "delegate",
        session_id,
        cwd,
        prompt=prompt,
        tool=tool,
        summary=description.strip() if isinstance(description, str) and description.strip() else None,
        subagent_type=kind.strip()[:MAX_ID_CHARS] if isinstance(kind, str) and kind.strip() else None,
    )


def _explore_event(
    session_id: str, cwd: str, tool: Any, tool_input: dict[str, Any], sub: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """Read: the file. Grep / Glob: the pattern and its scope (path, else
    the cwd)."""
    if tool in READ_TOOLS:
        return base.explore_event(AGENT, session_id, cwd, tool_input.get("file_path"), tool=tool, **sub)
    pattern = tool_input.get("pattern")
    scope = tool_input.get("path")
    return base.explore_event(
        AGENT,
        session_id,
        cwd,
        scope if isinstance(scope, str) and scope else [],
        search=pattern if isinstance(pattern, str) else "",
        tool=tool,
        **sub,
    )


# In-flight work that ends by itself and then wakes the session. Shells and
# monitors are not in it: a dev server or a log tail runs for as long as the
# session does, and would keep it from ever being asked.
WAKING_TASKS: tuple[str, ...] = ("subagent", "workflow")


def _turn_end(payload: dict[str, Any], session_id: str, cwd: str) -> Optional[dict[str, Any]]:
    """The main agent finished. None when it is not free for more work: its
    own subagents are still at it (it is woken when they finish, and stops
    again), or the person has it in plan mode, where it may not build
    anything. Claude Code runs no Stop hook after an interrupt.

    Nor when Cursor is the one asking. Its docs say it also runs the hooks in
    .claude/settings.json and takes `decision: "block"` as a follow-up, but its
    stop also fires for turns the person aborted, and it has a hook of its own
    (hivelane/adapters/cursor.py). What it really sends to a Claude Code hook
    is not documented and was not seen: these are the fields of its own stop
    payload, and Claude Code's has neither."""
    if "cursor_version" in payload or "status" in payload:
        return None
    tasks = payload.get("background_tasks")
    if isinstance(tasks, list) and any(isinstance(t, dict) and t.get("type") in WAKING_TASKS for t in tasks):
        return None
    if payload.get("permission_mode") == "plan":
        return None
    return base.turn_end_event(AGENT, session_id, cwd, payload.get("stop_hook_active"))


def normalize_payload(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Translate one hook stdin payload into NormalizedEvent-shaped JSON, or
    None if hivelane does not care about it."""
    event_name = payload.get("hook_event_name")
    session_id = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")
    sub = _subagent(payload)

    if event_name == "UserPromptSubmit":
        prompt = payload.get("prompt") or payload.get("user_prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        return _event("intent", session_id, cwd, prompt=prompt, **sub)

    if event_name in ("SubagentStart", "SubagentStop"):
        if not sub:
            return None
        kind = "subagent_start" if event_name == "SubagentStart" else "subagent_stop"
        return _event(kind, session_id, cwd, **sub)

    if event_name == "Stop":
        return None if sub else _turn_end(payload, session_id, cwd)

    if event_name not in ("PreToolUse", "PostToolUse"):
        return None

    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    if tool in DELEGATE_TOOLS:
        if event_name != "PreToolUse":
            return None
        return _delegate_event(session_id, cwd, tool, tool_input)
    if tool in EXPLORE_TOOLS:
        if event_name != "PreToolUse":
            return None
        return _explore_event(session_id, cwd, tool, tool_input, sub)
    if tool in PLAN_TOOLS:
        if event_name != "PostToolUse":
            return None
        steps, partial = _plan_steps(tool, tool_input, payload.get("tool_response"))
        event = base.plan_event(
            AGENT, session_id, cwd, _plan_text(tool, tool_input), tool=tool, steps=steps, partial=partial
        )
        if event is not None:
            event.update(sub)
        return event
    if tool in SHELL_TOOLS:
        # tool_input: {command, description, timeout, run_in_background}.
        # tool_response (stdout/stderr, possibly huge) is never read.
        kind = "pre_shell" if event_name == "PreToolUse" else "post_shell"
        return base.shell_event(
            AGENT,
            kind,
            session_id,
            cwd,
            tool_input.get("command"),
            tool=tool,
            call_id=payload.get("tool_use_id"),
            **sub,
        )
    if tool not in EDIT_TOOLS:
        return None
    file_path = _file_path(tool_input, cwd)
    if file_path is None:
        return None

    if event_name == "PreToolUse":
        return _event(
            "pre_edit",
            session_id,
            cwd,
            file_path=file_path,
            old_content=_read(file_path),
            tool=tool,
            edit_hints=_edit_hints(tool, tool_input),
            **sub,
        )
    return _event("post_edit", session_id, cwd, file_path=file_path, new_content=_read(file_path), tool=tool, **sub)


def _shell_reads(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """An `explore` event for a Bash command that reads or searches files,
    before it runs, like Read and Grep: agents use `cat`, `sed -n` and `grep`
    about as much as those tools."""
    tool_input = payload.get("tool_input")
    if (
        payload.get("hook_event_name") != "PreToolUse"
        or payload.get("tool_name") not in SHELL_TOOLS
        or not isinstance(tool_input, dict)
    ):
        return None
    event = base.shell_explore(
        AGENT,
        str(payload.get("session_id") or ""),
        str(payload.get("cwd") or ""),
        tool_input.get("command"),
        tool=payload["tool_name"],
        **_subagent(payload),
    )
    # `ls`, `find`: a listing tells a teammate nothing, and is not worth a
    # round trip to the daemon.
    return None if event is not None and event["search"] == "" else event


def normalize(payload: dict[str, Any]) -> Optional[NormalizedEvent]:
    """Translate one hook stdin payload, or None if hivelane does not care."""
    from hivelane.events import NormalizedEvent

    event = normalize_payload(payload)
    return None if event is None else NormalizedEvent(**event)


CALL_TO_ACTION = base.CALL_TO_ACTION
_ack_message = base.ack_message
ack_decision = base.ack_decision


def render_ack(event: dict[str, Any], ack: Any) -> str:
    """Stdout for Claude Code from NormalizedEvent- and EventAck-shaped JSON.

    Empty string means "no output, proceed". `ack` is whatever the daemon sent
    back; anything that is not a well-formed warn/block is treated as allow,
    which is the fail-open reading.
    """
    kind = event.get("kind")
    if kind == "turn_end":
        return render_continue(ack)
    context = base.ack_context(ack)
    if kind == "plan":
        return render_plan_ack(ack, context)
    if kind == "explore":
        return render_note("PreToolUse", ack)
    if kind not in base.DECIDING_KINDS:
        return render_context(kind, context, base.ack_status(ack))
    decision = ack_decision(ack)
    if decision == "allow":
        return render_context(kind, context)

    message = " | ".join(m for m in (base.agent_message(ack, decision, event.get("file_path")), context) if m)
    # What the person watching sees in the chat: a short card. The agent
    # reads its own text (permissionDecisionReason / additionalContext).
    card = base.ack_card(ack, decision, event.get("file_path"))

    if decision == "block":
        return hook_json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": message,
                },
                "systemMessage": card,
            }
        )

    if not message:
        return hook_json.dumps({"systemMessage": card})
    # warn: no permissionDecision, so Claude Code's normal permission flow still
    # applies, emitting "allow" here would silently auto-approve the edit.
    return hook_json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": message,
            },
            "systemMessage": card,
        }
    )


def render_continue(ack: Any) -> str:
    """Stop's documented way to go on: `decision: "block"` refuses the stop,
    not a tool, and `reason` is what the agent reads. Every tool it then uses
    still goes through the person's own permission rules."""
    text = base.continue_prompt(ack)
    return hook_json.dumps({"decision": "block", "reason": text}) if text else ""


def render_note(hook_event: str, ack: Any) -> str:
    """A shared exploration note as model context; never a permission
    decision, and no chat message (notes are for the agent)."""
    note = base.context_note(ack)
    if not note:
        return ""
    return hook_json.dumps(
        {"hookSpecificOutput": {"hookEventName": hook_event, "additionalContext": f"Hivelane shared notes: {note}"}}
    )


# Which hook each context-carrying event kind came from: additionalContext
# must name it (UserPromptSubmit, PreToolUse and PostToolUse all accept it).
CONTEXT_HOOK_EVENTS = {
    "intent": "UserPromptSubmit",
    "pre_edit": "PreToolUse",
    "post_edit": "PostToolUse",
    "plan": "PostToolUse",
}


def render_context(kind: Any, context: str, status: str = "") -> str:
    """Model-visible context alone (no permission decision, so the agent's
    own approval flow is untouched), plus a one-line notice for the person."""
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
        answer["systemMessage"] = f"{base.CARD_MARK}: a teammate's agent sent a request (hivelane status)"
    return hook_json.dumps(answer)


def render_plan_ack(ack: Any, context: str = "") -> str:
    """A plan's overlaps as context for the agent; never a permission decision."""
    if not isinstance(ack, dict) or ack_decision(ack) == "allow":
        return render_context("plan", context)
    # The reason carries teammates' names, paths and plan summaries: room text,
    # so it is flattened and capped like every other ack (base.clean_text).
    reason = base.clean_text(ack.get("reason"), base.MAX_REASON_CHARS)
    if not reason:
        return render_context("plan", context)
    return hook_json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": f"Hivelane heads-up: {reason}" + (f" | {context}" if context else ""),
            },
            "systemMessage": f"Hivelane: {reason}",
        }
    )


def render_response(event: NormalizedEvent, ack: EventAck) -> str:
    """Stdout for Claude Code. Empty string means "no output, proceed"."""
    return render_ack(event.model_dump(), ack.model_dump())


# Events whose JSON output Claude Code surfaces to the user via systemMessage
# without it changing what the agent does next.
NOTICE_EVENT_KINDS: tuple[str, ...] = ("intent", "pre_edit", "pre_shell")


def render_notice(event: dict[str, Any], message: str) -> str:
    """A user-visible notice that never decides anything.

    Only `systemMessage`: a permissionDecision (or a non-zero exit) on an
    unreachable daemon would turn "Hivelane is down" into "your agent is
    stuck", which is the one thing the hook must never do.
    """
    if event.get("kind") not in NOTICE_EVENT_KINDS:
        return ""
    return hook_json.dumps({"systemMessage": message})


# --- the adapter contract (hivelane.adapters.base) ------------------------------


class ClaudeCodeAdapter(base.JsonHooksAdapter):
    id = AGENT
    label = "Claude Code"
    executables = ("claude",)
    config_dirs = (".claude",)
    capabilities = {"can_block": True, "has_intent": True, "has_post_edit": True}
    context_events = ("intent", "pre_edit", "post_edit", "plan")
    config_subpath = (".claude", "settings.json")
    turn_end_always = TURN_END_HOOK

    def hook_settings(self) -> dict[str, list[dict[str, Any]]]:
        return hook_settings(self.hook_command)

    def settings_for(self, scope: str) -> dict[str, list[dict[str, Any]]]:
        # Not in a project's settings: those can be committed, and a teammate's
        # older hivelane does not know --hold and would check nothing at all.
        return hook_settings(self.hook_command, hold=scope == base.USER_SCOPE)

    def turn_end_settings(self) -> dict[str, list[dict[str, Any]]]:
        return {"Stop": [{"hooks": [base.turn_end_hook(self.hook_command)]}]}

    def normalize(self, payload: Any) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            return []
        try:
            event = normalize_payload(payload)
            reads = _shell_reads(payload)
        except Exception:  # noqa: BLE001 - fail open on any malformed payload
            return []
        # The read goes first: on a tie its note is the answer rendered.
        return [e for e in (reads, event) if e is not None]

    def render(self, event: dict[str, Any], ack: Any) -> base.HookOutput:
        try:
            return base.HookOutput(render_ack(event, ack))
        except Exception:  # noqa: BLE001
            if event.get("kind") in base.DECIDING_KINDS and base.ack_decision(ack) == "block":
                return base.HookOutput(render_ack(event, {"decision": "block", "reason": base.GENERIC_BLOCK}))
            return base.PROCEED

    def render_notice(self, event: dict[str, Any], message: str) -> base.HookOutput:
        return base.HookOutput(render_notice(event, message))


ADAPTER = ClaudeCodeAdapter()
