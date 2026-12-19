"""Distill a SessionBundle into a live Tree of Intent."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from steerdeck.models import (
    AgentTranscript,
    Alert,
    CommandObservation,
    Decision,
    FileTouch,
    IntentNode,
    NormalizedEvent,
    SessionBundle,
    TreeOfIntent,
)

SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
DECISION_RE = re.compile(
    r"\b(I'll|I will|I'm going to|we should|decided|choose|chose|using|switch(?:ing)? to|"
    r"instead of|plan to|going with|will use)\b",
    re.I,
)
ASSUMPTION_RE = re.compile(
    r"\b(assum(?:e|es|ing|ption)|since|because|given that|as long as|should be|"
    r"expect(?:ed|ing)?|prefer(?:s|red)?)\b",
    re.I,
)
FALLBACK_RE = re.compile(
    r"\b(fallback|swallow(?:ed|ing)?|silently|empty (?:data)?frame|ignore (?:the )?error|"
    r"continue on (?:parse )?fail)\b",
    re.I,
)
AUTH_RE = re.compile(r"\bauth/", re.I)
MAX_ITEMS = 6
MAX_LEN = 220


def distill(bundle: SessionBundle) -> TreeOfIntent:
    by_id = {agent.node_id: agent for agent in bundle.agents}
    children: dict[str | None, list[AgentTranscript]] = {}
    for agent in bundle.agents:
        children.setdefault(agent.parent_id, []).append(agent)
    root_agent = by_id.get("root") or bundle.agents[0]
    root = _node_from_agent(root_agent, role="root")
    _attach_children(root, children, by_id)
    _apply_tree_alerts(root)
    return TreeOfIntent(
        session_id=bundle.ref.session_id,
        adapter=bundle.ref.adapter,
        cwd=bundle.cwd,
        root=root,
        updated_at=datetime.now(UTC).isoformat(),
        source_path=bundle.ref.path,
    )


def _attach_children(
    node: IntentNode,
    children: dict[str | None, list[AgentTranscript]],
    by_id: dict[str, AgentTranscript],
) -> None:
    for child_agent in children.get(node.id, []):
        child = _node_from_agent(child_agent, role="subagent")
        node.children.append(child)
        _attach_children(child, children, by_id)


def _node_from_agent(agent: AgentTranscript, role: str) -> IntentNode:
    prompts = [event.text for event in agent.events if event.kind == "prompt" and event.text]
    goal = _clip(prompts[-1] if prompts else agent.prompt or agent.name)
    spawn_prompt = _clip(agent.prompt) if agent.prompt else None
    assumptions = _collect(agent.events, ASSUMPTION_RE)
    decisions = [
        Decision(text=text, ts=ts, source="transcript") for text, ts in _collect_with_ts(agent.events, DECISION_RE)
    ]
    files = _files(agent.events)
    status = _status(agent)
    activity = _activity(agent.events)
    last_updated = next((event.ts for event in reversed(agent.events) if event.ts), None)
    alerts = _node_alerts(goal, decisions, files, agent.events)
    observations = _observations(agent.events)
    return IntentNode(
        id=agent.node_id,
        parent_id=agent.parent_id,
        role=role,  # type: ignore[arg-type]
        name=agent.name if role != "root" else "root",
        agent_type=agent.agent_type,
        status=status,
        goal=goal,
        assumptions=assumptions,
        decisions=decisions,
        files_touched=files,
        current_activity=activity,
        alerts=alerts,
        last_updated=last_updated,
        spawn_prompt=spawn_prompt,
        observations=observations,
    )


def _collect(events: list[NormalizedEvent], pattern: re.Pattern[str]) -> list[str]:
    return [text for text, _ts in _collect_with_ts(events, pattern)]


def _collect_with_ts(events: list[NormalizedEvent], pattern: re.Pattern[str]) -> list[tuple[str, str | None]]:
    found: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for event in events:
        if event.kind not in {"text", "thinking", "prompt"} or not event.text:
            continue
        for sentence in SENTENCE_SPLIT.split(event.text):
            cleaned = " ".join(sentence.split())
            if len(cleaned) < 12 or not pattern.search(cleaned):
                continue
            if pattern is ASSUMPTION_RE and DECISION_RE.search(cleaned):
                continue
            clipped = _clip(cleaned)
            key = clipped.lower()
            if key in seen:
                continue
            seen.add(key)
            found.append((clipped, event.ts))
    return found[-MAX_ITEMS:]


def _files(events: list[NormalizedEvent]) -> list[FileTouch]:
    latest: dict[str, FileTouch] = {}
    order: list[str] = []
    for event in events:
        if event.kind != "tool_call" or not event.file_paths:
            continue
        action = _action_for(event.tool_name)
        for path in event.file_paths:
            if path not in latest:
                order.append(path)
            latest[path] = FileTouch(path=path, action=action, ts=event.ts)
    return [latest[path] for path in order]


def _observations(events: list[NormalizedEvent]) -> list[CommandObservation]:
    found: list[CommandObservation] = []
    pending: dict[str, NormalizedEvent] = {}
    for event in events:
        if event.kind == "tool_call" and event.tool_use_id:
            pending[event.tool_use_id] = event
        if event.kind != "tool_result":
            continue
        source = pending.get(event.tool_use_id or "")
        tool = event.tool_name or (source.tool_name if source else None) or "tool"
        command = ""
        if source and source.tool_name == "Bash":
            command = str(source.tool_input.get("command") or "")
        elif tool == "Bash":
            command = str(event.tool_input.get("command") or "")
        output = event.text or ""
        interesting = event.is_error or _looks_test_output(command, output, tool)
        if not interesting and tool not in {"Bash", "pytest"}:
            continue
        if not output and not command:
            continue
        found.append(
            CommandObservation(
                tool=tool,
                command=command,
                output=_clip(output, 400),
                is_error=event.is_error or "FAILED" in output or "error" in output.lower(),
                ts=event.ts,
            )
        )
    return found[-MAX_ITEMS:]


def _looks_test_output(command: str, output: str, tool: str) -> bool:
    blob = f"{command}\n{output}\n{tool}".lower()
    return any(token in blob for token in ("pytest", "ruff", "unittest", "failed", "error", "traceback", "exit 1"))


def _action_for(tool_name: str | None) -> str:
    if tool_name in {"Write"}:
        return "write"
    if tool_name in {"Edit", "MultiEdit", "NotebookEdit"}:
        return "edit"
    if tool_name in {"Read"}:
        return "read"
    if tool_name in {"Grep", "Glob"}:
        return "search"
    return tool_name or "touch"


def _status(agent: AgentTranscript) -> str:
    if any(event.is_error for event in agent.events[-3:]):
        return "error"
    if agent.finished:
        return "done"
    if not agent.events:
        return "idle"
    last = agent.events[-1]
    if last.kind == "text" and last.stop_reason == "end_turn":
        return "waiting"
    return "running"


def _activity(events: list[NormalizedEvent]) -> str:
    for event in reversed(events):
        if event.kind == "tool_call":
            target = event.file_paths[0] if event.file_paths else ""
            command = ""
            if event.tool_name == "Bash":
                command = str(event.tool_input.get("command") or "")[:80]
            detail = target or command
            return f"{event.tool_name} {detail}".strip()
        if event.kind == "spawn":
            return f"spawned subagent: {_clip(event.text, 80)}"
        if event.kind == "text" and event.text:
            return _clip(event.text, 120)
        if event.kind == "prompt":
            return "working from latest instruction"
    return "idle"


def _node_alerts(
    goal: str,
    decisions: list[Decision],
    files: list[FileTouch],
    events: list[NormalizedEvent],
) -> list[Alert]:
    alerts: list[Alert] = []
    blob = " ".join(
        [goal]
        + [decision.text for decision in decisions]
        + [event.text for event in events if event.kind in {"text", "thinking"}]
    )
    if FALLBACK_RE.search(blob):
        alerts.append(
            Alert(
                level="drift",
                text="Silent fallback language detected — failures may be swallowed instead of surfaced.",
            )
        )
    if AUTH_RE.search(goal) is None:
        touched_auth = [touch.path for touch in files if AUTH_RE.search(touch.path)]
        if touched_auth:
            alerts.append(
                Alert(
                    level="warn",
                    text=f"Touched auth path(s): {', '.join(touched_auth)}",
                )
            )
    return alerts


def _apply_tree_alerts(root: IntentNode) -> None:
    root_blob = " ".join([root.goal] + root.assumptions + [d.text for d in root.decisions])
    protect_auth = bool(re.search(r"auth", root_blob, re.I)) and bool(
        re.search(r"untouched|leave|do not|don't|keep", root_blob, re.I)
    )
    if not protect_auth:
        return
    for node in root.walk():
        if node.id == root.id:
            continue
        touched = [touch.path for touch in node.files_touched if AUTH_RE.search(touch.path)]
        if touched and not any("auth" in alert.text for alert in node.alerts):
            node.alerts.append(
                Alert(
                    level="drift",
                    text=f"Root asked to leave auth untouched, but this node touched {', '.join(touched)}.",
                )
            )


def _clip(text: str, limit: int = MAX_LEN) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"
