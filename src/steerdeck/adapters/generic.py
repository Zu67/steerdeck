"""Cursor / generic JSONL adapters.

Natively tested shapes (see tests/test_generic_adapter.py and tests/test_e2e_live.py):

1. Claude-like JSONL — `type: user|assistant`, `message.content` blocks with
   `tool_use` / `tool_result`. Same as the Claude Code adapter.
2. OpenAI-style chat JSONL — `role: user|assistant|tool` with `content` and
   optional `tool_calls`.
3. Cursor-ish / hook-event JSONL — `hook_event_name` plus `tool_name` /
   `tool_input` / `tool_response`, or flattened `{type: tool_call|tool_result}`.

The generic adapter is the extension point for any append-only JSONL transcript.
The `cursor` adapter is the same parser with a Cursor-oriented discover path.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from steerdeck.adapters.base import SessionAdapter
from steerdeck.adapters.claude_code import (
    _agent_id_from_file,
    _load_meta,
    _looks_finished,
    _stat_token,
    _subagent_files,
    events_from_records,
)
from steerdeck.jsonl import read_jsonl
from steerdeck.models import AgentTranscript, SessionBundle, SessionRef


def _looks_claude(record: dict[str, Any]) -> bool:
    return record.get("type") in {"user", "assistant", "system", "human"} and (
        "message" in record or "content" in record or "timestamp" in record
    )


def _normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    """Map OpenAI / Cursor / hook-event records onto the Claude-like shape."""
    if _looks_claude(record):
        return record
    if record.get("hook_event_name") or record.get("hookEventName"):
        return _from_hook(record)
    role = record.get("role") or record.get("type")
    if role in {"user", "human"}:
        content = record.get("content") or (record.get("message") or {}).get("content") or record.get("text")
        return {
            "type": "user",
            "timestamp": record.get("timestamp") or record.get("createdAt"),
            "sessionId": record.get("sessionId") or record.get("session_id"),
            "cwd": record.get("cwd"),
            "uuid": record.get("uuid") or record.get("id"),
            "parentUuid": record.get("parentUuid") or record.get("parent_uuid"),
            "message": {"role": "user", "content": content},
        }
    if role in {"assistant", "ai", "model"}:
        content = record.get("content")
        blocks: list[dict[str, Any]] = []
        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            blocks.extend(item for item in content if isinstance(item, dict))
        for call in record.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            arguments = function.get("arguments") or call.get("arguments") or call.get("input") or {}
            if isinstance(arguments, str):
                arguments = {"raw": arguments}
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.get("id"),
                    "name": function.get("name") or call.get("name") or call.get("tool"),
                    "input": arguments if isinstance(arguments, dict) else {},
                }
            )
        if record.get("tool") and record.get("input"):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": record.get("id"),
                    "name": record.get("tool"),
                    "input": record.get("input") if isinstance(record.get("input"), dict) else {},
                }
            )
        return {
            "type": "assistant",
            "timestamp": record.get("timestamp") or record.get("createdAt"),
            "sessionId": record.get("sessionId") or record.get("session_id"),
            "cwd": record.get("cwd"),
            "uuid": record.get("uuid") or record.get("id"),
            "parentUuid": record.get("parentUuid") or record.get("parent_uuid"),
            "message": {
                "role": "assistant",
                "content": blocks,
                "stop_reason": record.get("stop_reason") or record.get("finish_reason"),
            },
        }
    if role in {"tool", "tool_result"} or record.get("type") == "tool_result":
        return {
            "type": "user",
            "timestamp": record.get("timestamp"),
            "sessionId": record.get("sessionId") or record.get("session_id"),
            "cwd": record.get("cwd"),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": record.get("tool_call_id") or record.get("tool_use_id") or record.get("id"),
                        "content": record.get("content") or record.get("output") or record.get("text") or "",
                        "is_error": bool(record.get("is_error") or record.get("isError")),
                    }
                ],
            },
        }
    if record.get("type") in {"tool_call", "tool_use"}:
        return {
            "type": "assistant",
            "timestamp": record.get("timestamp"),
            "sessionId": record.get("sessionId"),
            "cwd": record.get("cwd"),
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": record.get("id") or record.get("tool_use_id"),
                        "name": record.get("name") or record.get("tool") or record.get("tool_name"),
                        "input": record.get("input") or record.get("tool_input") or {},
                    }
                ],
            },
        }
    return record


def _from_hook(record: dict[str, Any]) -> dict[str, Any]:
    event_name = str(record.get("hook_event_name") or record.get("hookEventName") or "")
    tool_name = str(record.get("tool_name") or record.get("toolName") or "")
    tool_input = record.get("tool_input") or record.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    if event_name in {"PreToolUse", "PostToolUse"} and tool_name:
        kind = "tool_result" if event_name == "PostToolUse" else "tool_use"
        if kind == "tool_use":
            return {
                "type": "assistant",
                "timestamp": record.get("timestamp"),
                "sessionId": record.get("session_id") or record.get("sessionId"),
                "cwd": record.get("cwd"),
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": record.get("tool_use_id") or record.get("id"),
                            "name": tool_name,
                            "input": tool_input,
                        }
                    ],
                },
            }
        return {
            "type": "user",
            "timestamp": record.get("timestamp"),
            "sessionId": record.get("session_id") or record.get("sessionId"),
            "cwd": record.get("cwd"),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": record.get("tool_use_id") or record.get("id"),
                        "content": record.get("tool_response") or record.get("toolResponse") or "",
                        "is_error": bool(record.get("is_error")),
                    }
                ],
            },
        }
    text = record.get("prompt") or record.get("text") or event_name
    return {
        "type": "user",
        "timestamp": record.get("timestamp"),
        "sessionId": record.get("session_id") or record.get("sessionId"),
        "cwd": record.get("cwd"),
        "message": {"role": "user", "content": str(text or "")},
    }


def _first_cwd(records: list[dict[str, Any]]) -> str | None:
    for record in records:
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd:
            return cwd
    return None


def _session_id(path: Path, records: list[dict[str, Any]]) -> str:
    for record in records:
        sid = record.get("sessionId") or record.get("session_id")
        if isinstance(sid, str) and sid:
            return sid
    return path.stem


class GenericJsonlAdapter(SessionAdapter):
    """Load a single JSONL transcript (root agent) plus optional `subagents/`."""

    name = "generic"

    def discover(self, root: Path | None = None) -> list[SessionRef]:
        if root is None:
            return []
        base = Path(root)
        if base.is_file():
            return [self.resolve(base)]
        refs: list[SessionRef] = []
        if not base.exists():
            return refs
        for jsonl in sorted(base.rglob("*.jsonl")):
            if jsonl.parent.name == "subagents" or "subagents" in jsonl.parts:
                continue
            try:
                refs.append(self.resolve(jsonl))
            except ValueError:
                continue
        return refs

    def resolve(self, target: Path) -> SessionRef:
        path = Path(target).expanduser().resolve()
        if path.is_dir():
            candidates = [
                child for child in path.rglob("*.jsonl") if child.is_file() and "subagents" not in child.parts
            ]
            if not candidates:
                raise ValueError(f"No JSONL transcript found under {path}")
            path = max(candidates, key=lambda item: item.stat().st_mtime)
        if not path.exists() or path.suffix != ".jsonl":
            raise ValueError(f"Not a JSONL transcript: {path}")
        records = read_jsonl(path)
        return SessionRef(
            adapter=self.name,
            session_id=_session_id(path, records),
            path=str(path),
            cwd=_first_cwd(records),
            label=path.name,
        )

    def load(self, ref: SessionRef) -> SessionBundle:
        path = Path(ref.path)
        records = [_normalize_record(item) for item in read_jsonl(path)]
        cwd = _first_cwd(records) or ref.cwd
        events = events_from_records(records, "root")
        prompt = next((event.text for event in events if event.kind == "prompt"), "")
        agents = [
            AgentTranscript(
                node_id="root",
                parent_id=None,
                name="root",
                agent_type="root",
                spawn_depth=0,
                finished=any(event.stop_reason == "end_turn" for event in events) or _looks_finished(events, False),
                prompt=prompt,
                events=events,
                path=str(path),
            )
        ]
        spawn_by_tool = {event.tool_use_id: event for event in events if event.kind == "spawn" and event.tool_use_id}
        loaded: dict[str, AgentTranscript] = {}
        for jsonl, meta_path in _subagent_files(path):
            meta = _load_meta(meta_path)
            agent_id = str(meta.get("agentId") or _agent_id_from_file(jsonl))
            child_records = [_normalize_record(item) for item in read_jsonl(jsonl)]
            child_events = events_from_records(child_records, agent_id)
            child_prompt = next((event.text for event in child_events if event.kind == "prompt"), "")
            tool_use_id = meta.get("toolUseId") or meta.get("tool_use_id")
            if not child_prompt and tool_use_id and tool_use_id in spawn_by_tool:
                child_prompt = spawn_by_tool[tool_use_id].text
            parent_agent = meta.get("parentAgentId") or meta.get("parent_agent_id")
            loaded[agent_id] = AgentTranscript(
                node_id=agent_id,
                parent_id=str(parent_agent) if parent_agent else "root",
                name=str(meta.get("description") or meta.get("agentType") or agent_id),
                agent_type=meta.get("agentType"),
                spawn_depth=int(meta.get("spawnDepth") or 1),
                finished=bool(meta.get("finished")) or _looks_finished(child_events, False),
                prompt=child_prompt,
                events=child_events,
                path=str(jsonl),
                tool_use_id=str(tool_use_id) if tool_use_id else None,
            )
        agents.extend(sorted(loaded.values(), key=lambda item: (item.spawn_depth, item.node_id)))
        ref.cwd = cwd
        return SessionBundle(ref=ref, cwd=cwd, agents=agents)

    def fingerprint(self, ref: SessionRef) -> str:
        path = Path(ref.path)
        parts = [_stat_token(path)]
        for jsonl, meta in _subagent_files(path):
            parts.append(_stat_token(jsonl))
            parts.append(_stat_token(meta))
        return "|".join(parts)


class CursorAdapter(GenericJsonlAdapter):
    """Same parser as generic, with Cursor project discovery."""

    name = "cursor"

    def discover(self, root: Path | None = None) -> list[SessionRef]:
        if root is not None:
            return super().discover(root)
        env = os.environ.get("CURSOR_PROJECTS_DIR")
        base = Path(env) if env else Path.home() / ".cursor" / "projects"
        if not base.exists():
            return []
        return super().discover(base)
