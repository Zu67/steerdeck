from __future__ import annotations

from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.intent import distill


def test_tree_of_intent_extracts_goals_decisions_and_drift(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    tree = distill(adapter.load(adapter.resolve(demo_session["transcript"])))
    assert "auth/" in tree.root.goal or "auth" in tree.root.goal
    assert tree.root.children
    names = {child.name for child in tree.root.children}
    assert "Normalize ingest schema" in names
    assert "Harden ingest error handling" in names

    schema = tree.find("schema")
    errors = tree.find("errors")
    assert schema is not None and errors is not None
    assert [child.id for child in tree.root.children] == ["schema", "errors"]
    assert not any("DuckDB instead of pandas" in assumption for assumption in schema.assumptions)
    assert any("DuckDB" in decision.text for decision in schema.decisions)
    assert any(touch.path.endswith("normalize.py") for touch in schema.files_touched)
    assert any(alert.level == "drift" for alert in errors.alerts)
    assert schema.status == "done"
    assert errors.status == "running"
