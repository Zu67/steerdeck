from __future__ import annotations

import json
from pathlib import Path

from steerdeck.adapters import list_adapters
from steerdeck.adapters.generic import CursorAdapter, GenericJsonlAdapter


def test_generic_and_cursor_adapters_registered() -> None:
    names = list_adapters()
    assert "generic" in names
    assert "cursor" in names
    assert "claude-code" in names


def test_generic_adapter_openai_style_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "chat.jsonl"
    records = [
        {"role": "user", "content": "Fix the failing ingest tests", "sessionId": "c1", "cwd": str(tmp_path)},
        {
            "role": "assistant",
            "content": "I'll inspect ingest.py",
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {
                        "name": "Read",
                        "arguments": {"file_path": "src/ingest.py"},
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "def load():\n    return []\n"},
        {
            "role": "assistant",
            "content": "I'll edit the silent fallback.",
            "tool_calls": [
                {
                    "id": "call_2",
                    "function": {"name": "Edit", "arguments": {"file_path": "src/ingest.py"}},
                }
            ],
        },
    ]
    path.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    adapter = GenericJsonlAdapter()
    bundle = adapter.load(adapter.resolve(path))
    kinds = [event.kind for event in bundle.agents[0].events]
    assert "prompt" in kinds
    assert "tool_call" in kinds
    assert "tool_result" in kinds
    files = [path for event in bundle.agents[0].events for path in event.file_paths]
    assert "src/ingest.py" in files


def test_cursor_adapter_hook_event_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "hooks.jsonl"
    records = [
        {
            "hook_event_name": "UserPromptSubmit",
            "prompt": "Harden ingest",
            "session_id": "hook-1",
            "cwd": str(tmp_path),
        },
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/ingest.py"},
            "session_id": "hook-1",
            "cwd": str(tmp_path),
        },
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_response": "applied",
            "session_id": "hook-1",
        },
    ]
    path.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    adapter = CursorAdapter()
    bundle = adapter.load(adapter.resolve(path))
    events = bundle.agents[0].events
    assert any(event.kind == "prompt" for event in events)
    assert any(event.kind == "tool_call" and event.tool_name == "Edit" for event in events)
    assert bundle.ref.session_id == "hook-1"
