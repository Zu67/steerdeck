from __future__ import annotations

import pytest

from steerdeck.llm import SidecarResponseError, complete_json, extract_json_object
from steerdeck.models import (
    Decision,
    FileTouch,
    IntentNode,
    TreeOfIntent,
)
from steerdeck.sidecar import OpenAISidecar, parse_review_payload
from steerdeck.workspace import WorkspaceEvidence


def test_parse_review_payload_requires_schema() -> None:
    assert parse_review_payload({"verdict": "nope", "rationale": "x"}, "openai") is None
    assert parse_review_payload({"verdict": "accept"}, "openai") is None
    result = parse_review_payload(
        {
            "verdict": "pushback",
            "rationale": "DuckDB already chosen",
            "citations": [{"file": "src/normalize.py", "line": 12, "excerpt": "import duckdb"}],
            "suggested_directive": "Keep DuckDB",
        },
        "openai",
    )
    assert result is not None
    assert result.verdict == "pushback"
    assert result.citations[0].line == 12
    assert result.suggested_directive == "Keep DuckDB"


def test_extract_json_object_from_fence() -> None:
    text = '```json\n{"verdict": "accept", "rationale": "ok", "citations": []}\n```'
    payload = extract_json_object(text)
    assert payload is not None
    assert payload["verdict"] == "accept"


def test_complete_json_retries_on_schema_failure(monkeypatch) -> None:
    replies = [
        '{"verdict": "nope", "rationale": "bad schema", "citations": []}',
        '{"verdict": "accept", "rationale": "ok", "citations": []}',
    ]

    def fake_complete(provider, user, *, system=None, max_tokens=1200):
        return replies.pop(0)

    monkeypatch.setattr("steerdeck.llm.complete_chat", fake_complete)
    payload = complete_json(
        "openai",
        "review this",
        retries=1,
        validate=lambda item: item.get("verdict") in {"accept", "pushback", "clarify"},
    )
    assert payload["verdict"] == "accept"
    assert replies == []


def test_complete_json_retries_then_raises(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_complete(provider, user, *, system=None, max_tokens=1200):
        calls["n"] += 1
        return "not json at all"

    monkeypatch.setattr("steerdeck.llm.complete_chat", fake_complete)
    with pytest.raises(SidecarResponseError, match="invalid JSON"):
        complete_json("openai", "review this", retries=1)
    assert calls["n"] == 2


def test_openai_sidecar_assembles_evidence_prompt(monkeypatch) -> None:
    captured: dict[str, str] = {}

    def fake_complete_json(provider, user, *, system=None, max_tokens=1200, retries=1, validate=None):
        captured["user"] = user
        captured["system"] = system or ""
        return {
            "verdict": "pushback",
            "rationale": "Silent fallback hides parse failures.",
            "citations": [{"file": "src/ingest.py", "line": 4, "excerpt": "return []"}],
            "suggested_directive": "Don't add a fallback here",
        }

    monkeypatch.setattr("steerdeck.sidecar.complete_json", fake_complete_json)
    root = IntentNode(
        id="root",
        parent_id=None,
        role="root",
        name="root",
        agent_type="root",
        status="running",
        goal="Reliable ingest. Leave auth/ untouched.",
        assumptions=[],
        decisions=[Decision(text="I'll catch errors and return an empty DataFrame fallback.")],
        files_touched=[FileTouch(path="src/ingest.py", action="edit")],
        current_activity="Edit src/ingest.py",
    )
    tree = TreeOfIntent(
        session_id="s",
        adapter="claude-code",
        cwd=None,
        root=root,
        updated_at="now",
        source_path="s.jsonl",
    )
    evidence = WorkspaceEvidence(
        git_status=" M src/ingest.py",
        git_diff="# unstaged\n+++ b/src/ingest.py\n@@ -1,2 +1,4 @@\n+    except Exception:\n+        return []\n",
        files={"src/ingest.py": "def load():\n    try:\n        return 1\n    except Exception:\n        return []\n"},
    )
    result = OpenAISidecar().review("use a silent fallback", root, tree, evidence.files, evidence=evidence)
    assert result.verdict == "pushback"
    assert "git_diff" in captured["user"]
    assert "src/ingest.py" in captured["user"]
    assert "verdict" in captured["system"]
    assert "workspace_evidence" in captured["user"]
    assert result.citations[0].file == "src/ingest.py"
