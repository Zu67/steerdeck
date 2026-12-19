from __future__ import annotations

from pathlib import Path

import pytest

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.intent import distill
from steerdeck.llm import SidecarSetupError
from steerdeck.mock_sidecar import MockSidecar
from steerdeck.sidecar import build_sidecar, gather_files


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
    assert result.citations
    assert result.citations[0].file.endswith("normalize.py")
    assert result.citations[0].line is not None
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
    assert result.citations
    assert result.citations[0].file.endswith("ingest.py")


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


def test_build_sidecar_fails_without_keys(monkeypatch) -> None:
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    monkeypatch.delenv("STEERDECK_REVIEWER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(SidecarSetupError, match="ANTHROPIC_API_KEY"):
        build_sidecar()


def test_build_sidecar_auto_selects_anthropic(monkeypatch) -> None:
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert build_sidecar().name == "anthropic"


def test_build_sidecar_auto_selects_openai(monkeypatch) -> None:
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert build_sidecar().name == "openai"


def test_build_sidecar_mock_only_when_explicit(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert build_sidecar("mock").name == "mock"
    monkeypatch.setenv("STEERDECK_SIDECAR", "mock")
    assert build_sidecar().name == "mock"


def test_production_sidecar_module_has_no_demo_regexes() -> None:
    text = Path("src/steerdeck/sidecar.py").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "sqlite" not in lowered
    assert "duckdb" not in lowered
    assert "fallback_re" not in lowered
    assert "auth_re" not in lowered
