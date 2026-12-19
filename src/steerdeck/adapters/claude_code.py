"""Claude Code JSONL session and nested subagent adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from steerdeck.adapters.base import SessionAdapter
from steerdeck.models import AgentTranscript, NormalizedEvent, SessionBundle, SessionRef

FILE_KEYS = ("file_path", "path", "filePath", "notebook_path", "target_file")
SPAWN_TOOLS = {"Agent", "Task"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Grep", "Glob"}


def default_claude_root() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    if config:
        return Path(config) / "projects"
    return Path.home() / ".claude" / "projects"


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read an append-only JSONL transcript, tolerating a partial last line."""
    if not path.exists():
        return []
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    records: list[dict[str, Any]] = []
    lines = text.splitlines()
    ends_with_newline = text.endswith("\n") or text.endswith("\r\n")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            # A live file can end mid-record; skip only that trailing fragment.
            if index == len(lines) - 1 and not ends_with_newline:
                continue
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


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
    return paths


def _is_human_prompt(record: dict[str, Any]) -> bool:
    if record.get("type") != "user" or record.get("isMeta"):
        return False
    message = record.get("message") or {}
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


def events_from_records(records: list[dict[str, Any]], node_id: str) -> list[NormalizedEvent]:
    events: list[NormalizedEvent] = []
    for record in records:
        ts = record.get("timestamp")
        rtype = record.get("type")
        if rtype == "user":
            if _is_human_prompt(record):
                text = _text_from_content((record.get("message") or {}).get("content"))
                events.append(NormalizedEvent(ts=ts, node_id=node_id, kind="prompt", text=text))
                continue
            message = record.get("message") or {}
            for block in _content_blocks(message):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                events.append(
                    NormalizedEvent(
                        ts=ts,
                        node_id=node_id,
                        kind="tool_result",
                        text=_text_from_content(block.get("content")),
                        tool_use_id=block.get("tool_use_id"),
                        is_error=bool(block.get("is_error")),
                    )
                )
            continue
        if rtype == "assistant":
            message = record.get("message") or {}
            stop_reason = message.get("stop_reason") if isinstance(message, dict) else None
            for block in _content_blocks(message):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    events.append(
                        NormalizedEvent(
                            ts=ts,
                            node_id=node_id,
                            kind="text",
                            text=str(block["text"]),
                            stop_reason=stop_reason,
                        )
                    )
                elif btype == "thinking" and block.get("thinking"):
                    events.append(
                        NormalizedEvent(
                            ts=ts,
                            node_id=node_id,
                            kind="thinking",
                            text=str(block["thinking"]),
                        )
                    )
                elif btype == "tool_use":
                    tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                    name = str(block.get("name") or "")
                    kind = "spawn" if name in SPAWN_TOOLS else "tool_call"
                    events.append(
                        NormalizedEvent(
                            ts=ts,
                            node_id=node_id,
                            kind=kind,
                            text=_spawn_text(tool_input) if kind == "spawn" else "",
                            tool_name=name,
                            tool_input=tool_input,
                            tool_use_id=block.get("id"),
                            file_paths=_file_paths(tool_input),
                            spawn_tool_use_id=block.get("id") if kind == "spawn" else None,
                            stop_reason=stop_reason,
                        )
                    )
            continue
        if rtype == "system" and record.get("subtype") == "compact_boundary":
            events.append(
                NormalizedEvent(ts=ts, node_id=node_id, kind="status", text="context compacted")
            )
    return events


def _spawn_text(tool_input: dict[str, Any]) -> str:
    return str(
        tool_input.get("prompt")
        or tool_input.get("description")
        or tool_input.get("task")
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
        sid = record.get("sessionId")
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
    folder = session_jsonl.with_suffix("") / "subagents"
    found: list[tuple[Path, Path]] = []
    if not folder.exists():
        return found
    for jsonl in sorted(folder.rglob("agent-*.jsonl")):
        meta = jsonl.with_name(jsonl.stem + ".meta.json")
        found.append((jsonl, meta))
    return found


def _agent_id_from_file(path: Path) -> str:
    stem = path.stem
    if stem.startswith("agent-"):
        return stem[len("agent-") :]
    return stem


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
            if jsonl.name == "journal.jsonl":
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
            candidates = [
                child
                for child in path.glob("*.jsonl")
                if child.is_file() and "subagents" not in child.parts
            ]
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
        root_events = events_from_records(records, "root")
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
            event.tool_use_id: event
            for event in root_events
            if event.kind == "spawn" and event.tool_use_id
        }
        loaded: dict[str, AgentTranscript] = {}
        pending_parent: dict[str, str | None] = {}
        for jsonl, meta_path in _subagent_files(path):
            meta = _load_meta(meta_path)
            agent_id = str(meta.get("agentId") or _agent_id_from_file(jsonl))
            child_records = read_jsonl(jsonl)
            events = events_from_records(child_records, agent_id)
            prompt = next((event.text for event in events if event.kind == "prompt"), "")
            tool_use_id = meta.get("toolUseId")
            if not prompt and tool_use_id and tool_use_id in spawn_by_tool:
                prompt = spawn_by_tool[tool_use_id].text
            parent_agent = meta.get("parentAgentId")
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
            pending_parent[agent_id] = parent_id
            for event in events:
                if event.kind == "spawn" and event.tool_use_id:
                    spawn_by_tool[event.tool_use_id] = event
        # Nested spawns may be linked only by toolUseId when parentAgentId is absent.
        tool_to_agent = {
            transcript.tool_use_id: transcript.node_id
            for transcript in loaded.values()
            if transcript.tool_use_id
        }
        for transcript in loaded.values():
            if transcript.parent_id and transcript.parent_id != "root":
                continue
            if transcript.tool_use_id:
                for parent in loaded.values():
                    if parent.node_id == transcript.node_id:
                        continue
                    if any(
                        event.kind == "spawn" and event.tool_use_id == transcript.tool_use_id
                        for event in parent.events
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
