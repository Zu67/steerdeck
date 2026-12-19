from __future__ import annotations

from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.intent import distill
from steerdeck.sidecar import MockSidecar, build_sidecar, gather_files


def _tree(demo_session: dict[str, Path]):
    adapter = ClaudeCodeAdapter()
    return distill(adapter.load(adapter.resolve(demo_session["transcript"])))


def test_mock_sidecar_pushback_on_sqlite(demo_session: dict[str, Path]) -> None:
    tree = _tree(demo_session)
    target = tree.find("schema")
    assert target is not None
    result = MockSidecar().review(
        "use SQLite instead of DuckDB",
        target,
        tree,
        gather_files(tree, target),
    )
    assert result.verdict == "pushback"
    assert "DuckDB" in result.argument
    assert result.evidence
    file_quotes = [item.quote for item in result.evidence if item.kind == "file"]
    assert file_quotes
    assert "import csv" not in file_quotes[0]


def test_mock_sidecar_accepts_no_fallback(demo_session: dict[str, Path]) -> None:
    tree = _tree(demo_session)
    target = tree.find("errors")
    assert target is not None
    result = MockSidecar().review(
        "don't add a fallback here",
        target,
        tree,
        gather_files(tree, target),
    )
    assert result.verdict == "accept"
    assert result.evidence


def test_mock_sidecar_pushback_on_auth_edit(demo_session: dict[str, Path]) -> None:
    tree = _tree(demo_session)
    result = MockSidecar().review(
        "rewrite auth/tokens.py while you are here",
        tree.root,
        tree,
        gather_files(tree, tree.root),
    )
    assert result.verdict == "pushback"
    assert "auth" in result.argument.lower()


def test_build_sidecar_defaults_to_mock(monkeypatch) -> None:
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    assert build_sidecar().name == "mock"
