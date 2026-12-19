"""Claude Code JSONL session and nested subagent adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from steerdeck.adapters.base import SessionAdapter
from steerdeck.jsonl import clip_text, clip_tool_input, read_jsonl
from steerdeck.models import AgentTranscript, NormalizedEvent, SessionBundle, SessionRef

FILE_KEYS = ("file_path", "path", "filePath", "notebook_path", "target_file", "targetFile")
SPAWN_TOOLS = {"Agent", "Task"}
MAX_EVENT_TEXT = 8000


def default_claude_root() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    if config:
        return Path(config) / "projects"
    return Path.home() / ".claude" / "projects"


def _content_blocks(message: Any) -> list[Any]:
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return []


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text" and block.get("text"):
                    parts.append(str(block["text"]))
                elif block.get("type") == "tool_result":
                    parts.append(_text_from_content(block.get("content")))
                elif block.get("content"):
                    parts.append(_text_from_content(block.get("content")))
        return "\n".join(part for part in parts if part)
    if isinstance(content, dict):
        return str(content.get("text") or content.get("content") or "")
    return ""


def _file_paths(tool_input: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in FILE_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, dict):
                for key in FILE_KEYS:
                    value = edit.get(key)
                    if isinstance(value, str) and value and value not in paths:
                        paths.append(value)
    return paths


def _is_human_prompt(record: dict[str, Any]) -> bool:
    if record.get("type") not in {"user", "human"} or record.get("isMeta"):
        return False
    message = record.get("message") or record
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {block.get("type") for block in content if isinstance(block, dict)}
        if kinds and kinds <= {"tool_result"}:
            return False
        return any(
            (isinstance(block, str) and block.strip())
            or (isinstance(block, dict) and block.get("type") == "text" and block.get("text"))
            for block in content
        )
    return False


def _event_meta(record: dict[str, Any], node_id: str) -> dict[str, Any]:
    return {
        "parent_uuid": str(record["parentUuid"]) if record.get("parentUuid") else None,
        "session_id": str(record["sessionId"]) if record.get("sessionId") else None,
        "is_sidechain": bool(record.get("isSidechain")),
        "uuid": str(record["uuid"]) if record.get("uuid") else None,
        "node_id": node_id,
        "ts": record.get("timestamp"),
    }


def events_from_records(records: list[dict[str, Any]], node_id: str) -> list[NormalizedEvent]:
    events: list[NormalizedEvent] = []
    tool_names: dict[str, str] = {}
    tool_inputs: dict[str, dict[str, Any]] = {}
    for record in records:
        rtype = record.get("type") or record.get("role")
        meta = _event_meta(record, node_id)
        if rtype in {"user", "human"}:
            if _is_human_prompt(record):
                text = _text_from_content((record.get("message") or record).get("content"))
                events.append(
                    NormalizedEvent(
                        kind="prompt",
                        text=clip_text(text, MAX_EVENT_TEXT),
                        **meta,
                    )
                )
                continue
            message = record.get("message") or record
            for block in _content_blocks(message):
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result" and not block.get("tool_use_id"):
                    continue
                tool_use_id = block.get("tool_use_id") or block.get("toolUseId")
                tool_name = tool_names.get(str(tool_use_id or ""), None)
                events.append(
                    NormalizedEvent(
                        kind="tool_result",
                        text=clip_text(_text_from_content(block.get("content")), MAX_EVENT_TEXT),
                        tool_use_id=str(tool_use_id) if tool_use_id else None,
                        tool_name=tool_name,
                        tool_input=tool_inputs.get(str(tool_use_id or ""), {}),
                        is_error=bool(block.get("is_error") or block.get("isError")),
                        file_paths=_file_paths(tool_inputs.get(str(tool_use_id or ""), {})),
                        **meta,
                    )
                )
            continue
        if rtype in {"assistant", "ai"}:
            message = record.get("message") or record
            stop_reason = message.get("stop_reason") if isinstance(message, dict) else None
            for block in _content_blocks(message):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    events.append(
                        NormalizedEvent(
                            kind="text",
                            text=clip_text(str(block["text"]), MAX_EVENT_TEXT),
                            stop_reason=stop_reason,
                            **meta,
                        )
                    )
                elif btype == "thinking" and (block.get("thinking") or block.get("text")):
                    events.append(
                        NormalizedEvent(
                            kind="thinking",
                            text=clip_text(str(block.get("thinking") or block.get("text")), MAX_EVENT_TEXT),
                            **meta,
                        )
                    )
                elif btype in {"tool_use", "tool_call"}:
                    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if not tool_input and isinstance(block.get("arguments"), dict):
                        tool_input = block["arguments"]
                    tool_input = clip_tool_input(tool_input)
                    name = str(block.get("name") or block.get("tool") or "")
                    kind = "spawn" if name in SPAWN_TOOLS else "tool_call"
                    tool_id = block.get("id") or block.get("tool_use_id")
                    if tool_id:
                        tool_names[str(tool_id)] = name
                        tool_inputs[str(tool_id)] = tool_input
                    events.append(
                        NormalizedEvent(
                            kind=kind,
                            text=clip_text(_spawn_text(tool_input), MAX_EVENT_TEXT) if kind == "spawn" else "",
                            tool_name=name,
                            tool_input=tool_input,
                            tool_use_id=str(tool_id) if tool_id else None,
                            file_paths=_file_paths(tool_input),
                            spawn_tool_use_id=str(tool_id) if kind == "spawn" and tool_id else None,
                            stop_reason=stop_reason,
                            **meta,
                        )
                    )
            continue
        if rtype == "system" and record.get("subtype") == "compact_boundary":
            events.append(NormalizedEvent(kind="status", text="context compacted", **meta))
            continue
        # Bare tool_result records (some exporters flatten them).
        if rtype in {"tool_result", "tool"}:
            tool_use_id = record.get("tool_use_id") or record.get("toolUseId")
            events.append(
                NormalizedEvent(
                    kind="tool_result",
                    text=clip_text(_text_from_content(record.get("content") or record.get("output")), MAX_EVENT_TEXT),
                    tool_use_id=str(tool_use_id) if tool_use_id else None,
                    tool_name=str(record.get("name") or tool_names.get(str(tool_use_id or ""), "") or "") or None,
                    is_error=bool(record.get("is_error") or record.get("isError")),
                    **meta,
                )
            )
    return events


def _spawn_text(tool_input: dict[str, Any]) -> str:
    return str(
        tool_input.get("prompt")
        or tool_input.get("description")
        or tool_input.get("task")
        or tool_input.get("instruction")
        or ""
    )


def _first_cwd(records: list[dict[str, Any]]) -> str | None:
    for record in records:
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd:
            return cwd
    return None


def _session_id_from_path(path: Path, records: list[dict[str, Any]]) -> str:
    for record in records:
        sid = record.get("sessionId") or record.get("session_id")
        if isinstance(sid, str) and sid:
            return sid
    return path.stem


def _load_meta(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _subagent_files(session_jsonl: Path) -> list[tuple[Path, Path]]:
    """Find nested subagent transcripts that belong to this session only.

    Claude Code writes `<session-id>/subagents/agent-*.jsonl` next to
    `<session-id>.jsonl`. A shared `<parent>/subagents/` folder is not
    consulted — that path mixes other sessions' agents into this tree.
    """
    folders = [
        session_jsonl.with_suffix("") / "subagents",
        session_jsonl.parent / session_jsonl.stem / "subagents",
    ]
    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for folder in folders:
        if not folder.exists():
            continue
        for jsonl in sorted(folder.rglob("agent-*.jsonl")):
            resolved = jsonl.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            meta = jsonl.with_name(jsonl.stem + ".meta.json")
            found.append((jsonl, meta))
    return found


def _agent_id_from_file(path: Path) -> str:
    stem = path.stem
    if stem.startswith("agent-"):
        return stem[len("agent-") :]
    return stem


def _split_sidechains(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Pull isSidechain records out of a parent JSONL into per-agent buckets."""
    root: list[dict[str, Any]] = []
    sidechains: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        agent_id = record.get("agentId") or record.get("agent_id")
        if record.get("isSidechain") and isinstance(agent_id, str) and agent_id and agent_id != "root":
            sidechains.setdefault(agent_id, []).append(record)
        else:
            root.append(record)
    return root, sidechains


class ClaudeCodeAdapter(SessionAdapter):
    name = "claude-code"

    def discover(self, root: Path | None = None) -> list[SessionRef]:
        base = Path(root) if root else default_claude_root()
        refs: list[SessionRef] = []
        if not base.exists():
            return refs
        if base.is_file() and base.suffix == ".jsonl":
            return [self.resolve(base)]
        for jsonl in sorted(base.rglob("*.jsonl")):
            if jsonl.parent.name == "subagents" or "subagents" in jsonl.parts:
                continue
            if jsonl.name in {"journal.jsonl", "debug.jsonl"}:
                continue
            try:
                refs.append(self.resolve(jsonl))
            except ValueError:
                continue
        refs.sort(key=lambda ref: Path(ref.path).stat().st_mtime, reverse=True)
        return refs

    def resolve(self, target: Path) -> SessionRef:
        path = Path(target).expanduser().resolve()
        if path.is_dir():
            candidates = [child for child in path.glob("*.jsonl") if child.is_file() and "subagents" not in child.parts]
            if not candidates:
                nested = list(path.rglob("*.jsonl"))
                candidates = [c for c in nested if "subagents" not in c.parts]
            if not candidates:
                raise ValueError(f"No Claude Code session JSONL found under {path}")
            path = max(candidates, key=lambda item: item.stat().st_mtime)
        if not path.exists() or path.suffix != ".jsonl":
            raise ValueError(f"Not a Claude Code transcript: {path}")
        records = read_jsonl(path)
        session_id = _session_id_from_path(path, records)
        cwd = _first_cwd(records)
        return SessionRef(
            adapter=self.name,
            session_id=session_id,
            path=str(path),
            cwd=cwd,
            label=path.name,
        )

    def load(self, ref: SessionRef) -> SessionBundle:
        path = Path(ref.path)
        records = read_jsonl(path)
        cwd = _first_cwd(records) or ref.cwd
        root_records, inline_sidechains = _split_sidechains(records)
        root_events = events_from_records(root_records, "root")
        root_prompt = next((event.text for event in root_events if event.kind == "prompt"), "")
        agents = [
            AgentTranscript(
                node_id="root",
                parent_id=None,
                name="root",
                agent_type="root",
                spawn_depth=0,
                finished=_looks_finished(root_events, meta_finished=False),
                prompt=root_prompt,
                events=root_events,
                path=str(path),
            )
        ]
        spawn_by_tool = {
            event.tool_use_id: event for event in root_events if event.kind == "spawn" and event.tool_use_id
        }
        loaded: dict[str, AgentTranscript] = {}
        for jsonl, meta_path in _subagent_files(path):
            meta = _load_meta(meta_path)
            agent_id = str(meta.get("agentId") or _agent_id_from_file(jsonl))
            child_records = read_jsonl(jsonl)
            extra = inline_sidechains.pop(agent_id, [])
            events = events_from_records([*extra, *child_records], agent_id)
            prompt = next((event.text for event in events if event.kind == "prompt"), "")
            tool_use_id = meta.get("toolUseId") or meta.get("tool_use_id")
            if not prompt and tool_use_id and tool_use_id in spawn_by_tool:
                prompt = spawn_by_tool[tool_use_id].text
            parent_agent = meta.get("parentAgentId") or meta.get("parent_agent_id")
            parent_id = str(parent_agent) if parent_agent else "root"
            name = str(meta.get("description") or meta.get("agentType") or agent_id)
            transcript = AgentTranscript(
                node_id=agent_id,
                parent_id=parent_id,
                name=name,
                agent_type=meta.get("agentType"),
                spawn_depth=int(meta.get("spawnDepth") or 1),
                finished=bool(meta.get("finished")) or _looks_finished(events, False),
                prompt=prompt,
                events=events,
                path=str(jsonl),
                tool_use_id=str(tool_use_id) if tool_use_id else None,
            )
            loaded[agent_id] = transcript
            for event in events:
                if event.kind == "spawn" and event.tool_use_id:
                    spawn_by_tool[event.tool_use_id] = event
        # Sidechain records that never got a subagents/*.jsonl file still form a node.
        for agent_id, child_records in inline_sidechains.items():
            if agent_id in loaded:
                loaded[agent_id].events.extend(events_from_records(child_records, agent_id))
                continue
            events = events_from_records(child_records, agent_id)
            prompt = next((event.text for event in events if event.kind == "prompt"), "")
            loaded[agent_id] = AgentTranscript(
                node_id=agent_id,
                parent_id="root",
                name=agent_id,
                agent_type="subagent",
                spawn_depth=1,
                finished=_looks_finished(events, False),
                prompt=prompt,
                events=events,
                path=str(path),
            )
        tool_to_agent = {
            transcript.tool_use_id: transcript.node_id for transcript in loaded.values() if transcript.tool_use_id
        }
        for transcript in loaded.values():
            if transcript.parent_id and transcript.parent_id != "root":
                continue
            if transcript.tool_use_id:
                for parent in loaded.values():
                    if parent.node_id == transcript.node_id:
                        continue
                    if any(
                        event.kind == "spawn" and event.tool_use_id == transcript.tool_use_id for event in parent.events
                    ):
                        transcript.parent_id = parent.node_id
                        break
            if transcript.parent_id not in loaded and transcript.parent_id != "root":
                transcript.parent_id = tool_to_agent.get(transcript.tool_use_id or "", "root")
                if transcript.parent_id not in loaded:
                    transcript.parent_id = "root"
        spawn_order = [
            event.tool_use_id
            for agent in [agents[0], *loaded.values()]
            for event in agent.events
            if event.kind == "spawn" and event.tool_use_id
        ]
        order_index = {tool_id: index for index, tool_id in enumerate(spawn_order)}
        agents.extend(
            sorted(
                loaded.values(),
                key=lambda item: (
                    item.spawn_depth,
                    order_index.get(item.tool_use_id or "", 10_000),
                    item.node_id,
                ),
            )
        )
        ref.cwd = cwd
        ref.session_id = _session_id_from_path(path, records)
        return SessionBundle(ref=ref, cwd=cwd, agents=agents)

    def fingerprint(self, ref: SessionRef) -> str:
        path = Path(ref.path)
        parts = [_stat_token(path)]
        sub_dir = path.with_suffix("") / "subagents"
        parts.append(_stat_token(sub_dir) if sub_dir.exists() else f"{sub_dir}:missing")
        for jsonl, meta in _subagent_files(path):
            parts.append(_stat_token(jsonl))
            parts.append(_stat_token(meta))
        return "|".join(parts)


def _stat_token(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return f"{path}:missing"
    return f"{path}:{stat.st_mtime_ns}:{stat.st_size}"


def _looks_finished(events: list[NormalizedEvent], meta_finished: bool) -> bool:
    if meta_finished:
        return True
    if not events:
        return False
    last = events[-1]
    if last.kind == "text" and last.stop_reason == "end_turn":
        return True
    return False
