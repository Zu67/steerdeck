from __future__ import annotations

import json
from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter, read_jsonl


def test_read_jsonl_skips_partial_trailing_line(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_bytes(b'{"type":"user","message":{"content":"hi"}}\n{"type":"assist')
    records = read_jsonl(path)
    assert len(records) == 1
    assert records[0]["type"] == "user"


def test_adapter_loads_nested_subagents(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    bundle = adapter.load(ref)
    ids = {agent.node_id for agent in bundle.agents}
    assert ids == {"root", "schema", "errors"}
    schema = next(agent for agent in bundle.agents if agent.node_id == "schema")
    errors = next(agent for agent in bundle.agents if agent.node_id == "errors")
    assert schema.parent_id == "root"
    assert errors.parent_id == "root"
    assert schema.finished is True
    assert any(event.kind == "spawn" for event in bundle.agents[0].events)
    assert any("DuckDB" in event.text for event in schema.events)
    assert any("fallback" in event.text.lower() for event in errors.events)


def test_adapter_discover_skips_subagent_files(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    refs = adapter.discover(demo_session["transcript"].parent)
    assert len(refs) == 1
    assert refs[0].session_id == "demo-pipeline-refactor"


def test_nested_parent_agent_id(tmp_path: Path) -> None:
    session = tmp_path / "sess.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess",
                "cwd": str(tmp_path),
                "message": {"role": "user", "content": "do the work"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-parent.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "sessionId": "sess",
                "agentId": "parent",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_child",
                            "name": "Agent",
                            "input": {"prompt": "nested task"},
                        }
                    ]
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sub / "agent-parent.meta.json").write_text(
        json.dumps({"agentId": "parent", "description": "parent", "spawnDepth": 1}),
        encoding="utf-8",
    )
    (sub / "agent-child.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess",
                "agentId": "child",
                "message": {"role": "user", "content": "nested task"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sub / "agent-child.meta.json").write_text(
        json.dumps(
            {
                "agentId": "child",
                "description": "child",
                "parentAgentId": "parent",
                "toolUseId": "toolu_child",
                "spawnDepth": 2,
            }
        ),
        encoding="utf-8",
    )
    adapter = ClaudeCodeAdapter()
    bundle = adapter.load(adapter.resolve(session))
    child = next(agent for agent in bundle.agents if agent.node_id == "child")
    assert child.parent_id == "parent"
    assert child.spawn_depth == 2
