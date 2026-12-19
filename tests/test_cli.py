from __future__ import annotations

from pathlib import Path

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
