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


def test_read_jsonl_skips_malformed_and_huge_lines(tmp_path: Path) -> None:
    path = tmp_path / "messy.jsonl"
    huge = '{"type":"user","message":{"content":"' + ("a" * 2_100_000) + '"}}'
    path.write_text(
        '{"type":"user","message":{"content":"ok"}}\n'
        "{not json\n" + huge + "\n" + '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}\n',
        encoding="utf-8",
    )
    records = read_jsonl(path)
    types = [item.get("type") for item in records]
    assert types == ["user", "assistant"]


def test_adapter_correlates_bash_tool_results_and_task_spawns(tmp_path: Path) -> None:
    session = tmp_path / "sess.jsonl"
    records = [
        {
            "type": "user",
            "sessionId": "sess",
            "cwd": str(tmp_path),
            "parentUuid": None,
            "uuid": "u1",
            "message": {"role": "user", "content": "run tests"},
        },
        {
            "type": "assistant",
            "sessionId": "sess",
            "uuid": "a1",
            "parentUuid": "u1",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bash",
                        "name": "Bash",
                        "input": {"command": "pytest -q"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_task",
                        "name": "Task",
                        "input": {"prompt": "nested", "description": "child"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "sess",
            "uuid": "u2",
            "parentUuid": "a1",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bash",
                        "is_error": True,
                        "content": "FAILED tests/test_ingest.py",
                    }
                ],
            },
        },
    ]
    session.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    adapter = ClaudeCodeAdapter()
    bundle = adapter.load(adapter.resolve(session))
    events = bundle.agents[0].events
    bash_result = next(event for event in events if event.kind == "tool_result")
    assert bash_result.tool_name == "Bash"
    assert bash_result.is_error is True
    assert "FAILED" in bash_result.text
    assert any(event.kind == "spawn" and event.tool_name == "Task" for event in events)


def test_inline_sidechain_records_become_nodes(tmp_path: Path) -> None:
    session = tmp_path / "sess.jsonl"
    records = [
        {
            "type": "user",
            "sessionId": "sess",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "do work"},
        },
        {
            "type": "assistant",
            "sessionId": "sess",
            "isSidechain": True,
            "agentId": "inline",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "side work"}],
            },
        },
    ]
    session.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
    adapter = ClaudeCodeAdapter()
    bundle = adapter.load(adapter.resolve(session))
    assert {agent.node_id for agent in bundle.agents} == {"root", "inline"}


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
