from __future__ import annotations

import subprocess
from pathlib import Path

from steerdeck.models import (
    Citation,
    CommandObservation,
    Decision,
    FileTouch,
    IntentNode,
    TreeOfIntent,
)
from steerdeck.workspace import collect_evidence, ground_citations


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _tree(cwd: Path, observations: list[CommandObservation] | None = None) -> TreeOfIntent:
    root = IntentNode(
        id="root",
        parent_id=None,
        role="root",
        name="root",
        agent_type="root",
        status="running",
        goal="Keep ingest reliable",
        assumptions=[],
        decisions=[Decision(text="I'll keep DuckDB")],
        files_touched=[FileTouch(path="src/ingest.py", action="edit")],
        current_activity="Edit src/ingest.py",
        observations=observations or [],
    )
    return TreeOfIntent(
        session_id="s",
        adapter="claude-code",
        cwd=str(cwd),
        root=root,
        updated_at="now",
        source_path="session.jsonl",
    )


def test_collect_evidence_includes_numbered_diff_and_commands(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    ingest = src / "ingest.py"
    ingest.write_text("def load():\n    return 1\n", encoding="utf-8")
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    ingest.write_text(
        "def load():\n    try:\n        return 1\n    except Exception:\n        return []\n",
        encoding="utf-8",
    )
    tree = _tree(
        tmp_path,
        [
            CommandObservation(
                tool="Bash",
                command="pytest -q",
                output="FAILED tests/test_ingest.py::test_load - ValueError",
                is_error=True,
            )
        ],
    )
    evidence = collect_evidence(tree, tree.root, "don't add a fallback in src/ingest.py")
    assert "src/ingest.py" in evidence.git_status or "ingest.py" in evidence.git_status
    assert "except Exception" in evidence.git_diff
    assert evidence.snippets
    numbered = evidence.snippets[0].numbered()
    assert "|" in numbered
    assert any("pytest" in item["command"] or "FAILED" in item["output"] for item in evidence.commands)
    grounded = ground_citations(
        [Citation(file="src/ingest.py", line=None, excerpt="except Exception:")],
        evidence,
    )
    assert grounded[0].line is not None
    assert grounded[0].line >= 1
