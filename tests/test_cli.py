from __future__ import annotations

from pathlib import Path

import pytest

from steerdeck import __version__
from steerdeck.cli import main


def test_headless_demo(tmp_path: Path, capsys) -> None:
    code = main(["demo", "--headless", "--dir", str(tmp_path / "demo")])
    captured = capsys.readouterr()
    assert code == 0
    assert "PUSHBACK" in captured.out
    assert "ACCEPT" in captured.out
    assert "additionalContext" in captured.out


def test_tree_command(demo_session: dict[str, Path], capsys) -> None:
    code = main(["tree", str(demo_session["transcript"])])
    captured = capsys.readouterr()
    assert code == 0
    assert "root" in captured.out
    assert "DuckDB" in captured.out or "Normalize" in captured.out


def test_hook_print_config(capsys) -> None:
    code = main(["hook", "print-config"])
    captured = capsys.readouterr()
    assert code == 0
    assert "PreToolUse" in captured.out


def test_version_flag(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out
    assert captured.out.strip() == f"steerdeck {__version__}"


def test_headless_demo_labels_offline_mode(tmp_path: Path, capsys) -> None:
    code = main(["demo", "--headless", "--dir", str(tmp_path / "demo2")])
    captured = capsys.readouterr()
    assert code == 0
    assert "OFFLINE DEMO MODE" in captured.out


def test_serve_fails_fast_without_api_keys(demo_session: dict[str, Path], monkeypatch, capsys) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    monkeypatch.delenv("STEERDECK_REVIEWER", raising=False)
    code = main(["serve", str(demo_session["transcript"]), "--no-browser"])
    captured = capsys.readouterr()
    assert code == 2
    assert "ANTHROPIC_API_KEY" in captured.err
    assert "--demo" in captured.err
    assert "silently fall back" in captured.err or "canned regex" in captured.err
