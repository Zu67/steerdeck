"""Claude Code hook helper: deliver settled steering at the next safe point."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from steerdeck.sidecar import build_sidecar
from steerdeck.steering import SteeringStore, default_state_dir

SAFE_EVENTS = {
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Stop",
    "SubagentStart",
    "SubagentStop",
    "SessionStart",
}


def hook_config_snippet(command: str = "steerdeck hook claude") -> dict[str, Any]:
    entry = {"hooks": [{"type": "command", "command": command}]}
    return {
        "hooks": {
            "SessionStart": [entry],
            "UserPromptSubmit": [entry],
            "PreToolUse": [{"matcher": "*", **entry}],
            "PostToolUse": [{"matcher": "*", **entry}],
            "Stop": [entry],
            "SubagentStart": [entry],
        }
    }


def run_claude_hook(stdin_text: str, state_dir: Path | None = None) -> str:
    """Read a Claude Code hook event and emit additionalContext for settled directives.

    Always succeeds from Claude Code's point of view: missing inbox or parse errors
    produce empty stdout so the worker is never blocked.
    """
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
    except json.JSONDecodeError:
        return ""
    if not isinstance(event, dict):
        return ""
    event_name = str(event.get("hook_event_name") or event.get("hookEventName") or "")
    if event_name and event_name not in SAFE_EVENTS:
        return ""
    session_id = str(event.get("session_id") or "")
    cwd = event.get("cwd")
    agent_id = event.get("agent_id")
    root = Path(state_dir) if state_dir else default_state_dir(str(cwd) if cwd else None)
    if not session_id:
        session_id = _infer_session_id(root)
    if not session_id:
        return ""
    store = SteeringStore(root, session_id, build_sidecar("mock"))
    pending = store.pending_delivery(str(agent_id) if agent_id else None)
    if not pending:
        return ""
    lines = [
        "Settled executive steering from steerdeck. Treat these as engineer decisions "
        "confirmed after sidecar review:"
    ]
    for directive in pending:
        target = directive.target_node_id
        lines.append(f"- Target `{target}`: {directive.text}")
    context = "\n".join(lines)
    store.mark_delivered([directive.id for directive in pending])
    payload = {
        "hookSpecificOutput": {
            "hookEventName": event_name or "PreToolUse",
            "additionalContext": context,
        }
    }
    return json.dumps(payload)


def _infer_session_id(state_dir: Path) -> str:
    inbox = state_dir / "inbox"
    if not inbox.exists():
        return ""
    sessions = [path.name for path in inbox.iterdir() if path.is_dir()]
    return sessions[0] if len(sessions) == 1 else ""
