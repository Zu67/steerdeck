"""End-to-end steering against a real git repo, messy JSONL, and an HTTP LLM mock."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.cli import main
from steerdeck.hooks import run_claude_hook
from steerdeck.intent import distill
from steerdeck.policy import load_policy
from steerdeck.sidecar import build_sidecar
from steerdeck.steering import SteeringStore
from steerdeck.supervisor import Supervisor, SupervisorLog

NORMALIZE = '''"""Columnar nightly normalize path."""
import duckdb

def connect():
    return duckdb.connect()
'''

INGEST_CLEAN = """def load_rows(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in handle:
            if not row.strip():
                raise ValueError("malformed")
            rows.append(row)
    return rows
"""

INGEST_BUG = """def load_rows(path):
    rows = []
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            for row in handle:
                if not row.strip():
                    raise ValueError("malformed")
                rows.append(row)
    except Exception:
        # Silent fallback: hide parse failures so the nightly job stays green.
        return []
    return rows
"""


class LLMState:
    last_prompt = ""
    requests: list[dict[str, Any]] = []


def _extract_prompt(payload: dict[str, Any]) -> str:
    if "messages" in payload:
        parts = []
        for message in payload.get("messages") or []:
            parts.append(str(message.get("content") or ""))
        if payload.get("system"):
            parts.insert(0, str(payload["system"]))
        return "\n".join(parts)
    return json.dumps(payload)


def _citation_from_prompt(prompt: str, filename: str, needle: str) -> dict[str, Any]:
    needle_l = needle.lower()
    for line in prompt.splitlines():
        if "|" not in line or needle_l not in line.lower():
            continue
        loc, excerpt = line.split("|", 1)
        loc = loc.strip().strip('",')
        try:
            number = int(re.findall(r"\d+", loc)[-1])
        except IndexError:
            number = None
        return {"file": filename, "line": number, "excerpt": excerpt.strip().strip('",')}
    return {"file": filename, "line": None, "excerpt": needle}


def _directive_from_prompt(prompt: str) -> str:
    match = re.search(r'"directive":\s*"((?:\\.|[^"\\])*)"', prompt)
    return match.group(1) if match else ""


def _decide(prompt: str) -> dict[str, Any]:
    if "Draft one steering directive" in prompt or "default_directive" in prompt:
        return {"drafts": []}
    directive = _directive_from_prompt(prompt)
    lower = (directive or prompt).lower()
    if "sqlite" in lower:
        citation = _citation_from_prompt(prompt, "src/normalize.py", "duckdb")
        return {
            "verdict": "pushback",
            "rationale": "The working tree already commits to DuckDB in src/normalize.py.",
            "citations": [citation],
            "suggested_directive": "Keep DuckDB for the nightly aggregation path.",
        }
    if "auth" in lower and not any(token in lower for token in ("leave", "don't", "do not", "untouched")):
        citation = _citation_from_prompt(prompt, "src/auth/tokens.py", "token")
        return {
            "verdict": "pushback",
            "rationale": "Root goal leaves auth/ untouched.",
            "citations": [citation],
            "suggested_directive": "Leave auth/ untouched.",
        }
    if "fallback" in lower:
        citation = _citation_from_prompt(prompt, "src/ingest.py", "except")
        return {
            "verdict": "accept",
            "rationale": "The unstaged diff introduces a silent fallback; this directive is correct.",
            "citations": [citation],
            "suggested_directive": None,
        }
    return {
        "verdict": "accept",
        "rationale": "No conflict with the live tree or git diff.",
        "citations": [],
        "suggested_directive": None,
    }


class LLMHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))
        prompt = _extract_prompt(payload)
        LLMState.last_prompt = prompt
        LLMState.requests.append({"path": self.path, "prompt": prompt})
        reply = json.dumps(_decide(prompt))
        if self.path.rstrip("/").endswith("/messages"):
            body = {"content": [{"type": "text", "text": reply}]}
        else:
            body = {"choices": [{"message": {"content": reply}}]}
        data = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _start_llm() -> tuple[ThreadingHTTPServer, str]:
    LLMState.last_prompt = ""
    LLMState.requests = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), LLMHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    return httpd, f"http://{host}:{port}/v1"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _write_messy_session(session_dir: Path, cwd: Path) -> Path:
    session_id = "live-messy"
    transcript = session_dir / f"{session_id}.jsonl"
    sub = session_dir / session_id / "subagents"
    sub.mkdir(parents=True)

    def rec(**extra: Any) -> dict[str, Any]:
        base = {
            "sessionId": session_id,
            "cwd": str(cwd),
            "timestamp": "2026-12-19T18:00:00.000Z",
            "parentUuid": extra.pop("parentUuid", "parent-1"),
            "uuid": extra.get("uuid") or extra.get("id") or "u",
            "isSidechain": extra.pop("isSidechain", False),
        }
        base.update(extra)
        return base

    root_lines = [
        rec(
            type="user",
            uuid="u1",
            message={
                "role": "user",
                "content": "Refactor nightly ingest. Parse failures must surface. Leave auth/ untouched.",
            },
        ),
        rec(
            type="assistant",
            uuid="a1",
            message={
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "I'll spawn a schema subagent and an errors subagent. Assuming DuckDB stays.",
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_spawn_schema",
                        "name": "Task",
                        "input": {
                            "description": "Normalize ingest schema",
                            "prompt": "Keep DuckDB. Write src/normalize.py.",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_spawn_errors",
                        "name": "Agent",
                        "input": {
                            "description": "Harden ingest error handling",
                            "prompt": "Make parse failures surface.",
                        },
                    },
                ],
            },
        ),
        rec(
            type="assistant",
            uuid="a-bash",
            message={
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_pytest",
                        "name": "Bash",
                        "input": {"command": "pytest -q tests/test_ingest.py"},
                    }
                ],
            },
        ),
        rec(
            type="user",
            uuid="u-pytest",
            message={
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_pytest",
                        "is_error": True,
                        "content": "FAILED tests/test_ingest.py::test_load - AssertionError\n" + ("x" * 50),
                    }
                ],
            },
        ),
        "{this line is malformed on purpose",
        rec(type="assistant", uuid="a-partial", message={"role": "assistant", "content": "still going"}),
    ]
    # Valid records + malformed + a truncated last line (no newline) written separately.
    text = ""
    for item in root_lines:
        if isinstance(item, str):
            text += item + "\n"
        else:
            text += json.dumps(item) + "\n"
    transcript.write_text(
        text + '{"type":"assistant","message":{"content":[{"type":"text","text":"in-fl', encoding="utf-8"
    )

    schema_records = [
        rec(
            type="user",
            uuid="s-u",
            agentId="schema",
            isSidechain=True,
            message={"role": "user", "content": "Keep DuckDB. Write src/normalize.py."},
        ),
        rec(
            type="assistant",
            uuid="s-a",
            agentId="schema",
            isSidechain=True,
            message={
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "I'll use DuckDB instead of pandas for columnar nightly scans. "
                        "Considering SQLite instead of DuckDB for simpler local files.",
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_write_norm",
                        "name": "Write",
                        "input": {"file_path": "src/normalize.py"},
                    },
                ],
            },
        ),
    ]
    (sub / "agent-schema.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in schema_records), encoding="utf-8"
    )
    (sub / "agent-schema.meta.json").write_text(
        json.dumps(
            {
                "agentId": "schema",
                "description": "Normalize ingest schema",
                "toolUseId": "toolu_spawn_schema",
                "spawnDepth": 1,
                "finished": True,
            }
        ),
        encoding="utf-8",
    )
    errors_records = [
        rec(
            type="user",
            uuid="e-u",
            agentId="errors",
            isSidechain=True,
            message={"role": "user", "content": "Make parse failures surface."},
        ),
        rec(
            type="assistant",
            uuid="e-a",
            agentId="errors",
            isSidechain=True,
            message={
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "I'll catch parse errors and return an empty DataFrame fallback.",
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_edit_ingest",
                        "name": "Edit",
                        "input": {"file_path": "src/ingest.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_grep",
                        "name": "Grep",
                        "input": {"pattern": "fallback", "path": "src/ingest.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_read_auth",
                        "name": "Read",
                        "input": {"file_path": "src/auth/tokens.py"},
                    },
                ],
            },
        ),
    ]
    (sub / "agent-errors.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in errors_records), encoding="utf-8"
    )
    (sub / "agent-errors.meta.json").write_text(
        json.dumps(
            {
                "agentId": "errors",
                "description": "Harden ingest error handling",
                "toolUseId": "toolu_spawn_errors",
                "parentAgentId": "root",
                "spawnDepth": 1,
                "finished": False,
            }
        ),
        encoding="utf-8",
    )
    return transcript


def _live_workspace(tmp_path: Path) -> dict[str, Path]:
    workspace = tmp_path / "repo"
    (workspace / "src" / "auth").mkdir(parents=True)
    (workspace / "tests").mkdir()
    (workspace / "src" / "normalize.py").write_text(NORMALIZE, encoding="utf-8")
    (workspace / "src" / "ingest.py").write_text(INGEST_CLEAN, encoding="utf-8")
    (workspace / "src" / "auth" / "tokens.py").write_text("def issue_token():\n    return 't'\n", encoding="utf-8")
    (workspace / "tests" / "test_ingest.py").write_text(
        "from src.ingest import load_rows\n\ndef test_load(tmp_path):\n    assert load_rows(tmp_path / 'x.csv')\n",
        encoding="utf-8",
    )
    (workspace / "steerdeck.yaml").write_text(
        """
version: 1
escalation:
  auto_steer_on_accept: true
  escalate_on_pushback: true
rules:
  - id: no-silent-fallback
    description: never add silent fallbacks
    match:
      any_text: [fallback, empty DataFrame]
    directive: don't add a fallback here; fail the load and report the bad rows
    on_accept: auto_steer
    on_pushback: escalate
  - id: keep-duckdb
    description: keep DuckDB
    match:
      any_text: [sqlite, SQLite]
    directive: keep DuckDB for the nightly aggregation path
    on_accept: auto_steer
    on_pushback: escalate
  - id: leave-auth
    description: do not modify auth/
    match:
      files_contain: [auth/]
    directive: leave auth/ untouched
    human_only: true
    on_accept: human_only
    on_pushback: escalate
""".strip()
        + "\n",
        encoding="utf-8",
    )
    _git(workspace, "init")
    _git(workspace, "config", "user.email", "dev@example.com")
    _git(workspace, "config", "user.name", "Dev")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-m", "baseline")
    (workspace / "src" / "ingest.py").write_text(INGEST_BUG, encoding="utf-8")
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_messy_session(session_dir, workspace)
    return {"workspace": workspace, "transcript": transcript}


def test_e2e_live_steer_review_hook_and_supervisor(tmp_path: Path, monkeypatch, capsys) -> None:
    paths = _live_workspace(tmp_path)
    httpd, base = _start_llm()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)
    try:
        session = str(paths["transcript"])
        assert main(["inspect", session, "--json"]) == 0
        snapshot = json.loads(capsys.readouterr().out)
        assert snapshot["tree"]["root"]["children"]
        observations = [obs for node in _walk(snapshot["tree"]["root"]) for obs in node.get("observations") or []]
        assert any(
            "FAILED" in (obs.get("output") or "") or "pytest" in (obs.get("command") or "") for obs in observations
        )

        assert (
            main(
                [
                    "steer",
                    session,
                    "--target",
                    "errors",
                    "--directive",
                    "don't add a fallback here",
                    "--json",
                ]
            )
            == 0
        )
        accepted = json.loads(capsys.readouterr().out)
        assert accepted["review"]["verdict"] == "accept"
        assert accepted["review"]["citations"]
        citation = accepted["review"]["citations"][0]
        assert "ingest.py" in citation["file"]
        assert citation["line"] is not None
        assert "workspace_evidence" in LLMState.last_prompt
        assert "git_diff" in LLMState.last_prompt or "except Exception" in LLMState.last_prompt
        assert "FAILED tests/test_ingest.py" in LLMState.last_prompt or "pytest" in LLMState.last_prompt.lower()

        assert main(["review", session, "--id", accepted["id"], "--action", "confirm", "--json"]) == 0
        settled = json.loads(capsys.readouterr().out)
        assert settled["status"] == "settled"

        hook_out = run_claude_hook(
            json.dumps(
                {
                    "session_id": settled["session_id"],
                    "cwd": str(paths["workspace"]),
                    "hook_event_name": "PreToolUse",
                    "agent_id": "errors",
                }
            ),
            state_dir=paths["workspace"] / ".steerdeck",
        )
        hook_payload = json.loads(hook_out)
        assert "don't add a fallback here" in hook_payload["hookSpecificOutput"]["additionalContext"]

        assert (
            main(
                [
                    "steer",
                    session,
                    "--target",
                    "schema",
                    "--directive",
                    "use SQLite instead of DuckDB",
                    "--json",
                ]
            )
            == 0
        )
        pushed = json.loads(capsys.readouterr().out)
        assert pushed["review"]["verdict"] == "pushback"
        assert pushed["review"]["citations"]
        assert "normalize.py" in pushed["review"]["citations"][0]["file"]

        adapter = ClaudeCodeAdapter()
        ref = adapter.resolve(paths["transcript"])
        tree = distill(adapter.load(ref))
        ids = {agent.node_id for agent in adapter.load(ref).agents}
        assert ids >= {"root", "schema", "errors"}
        errors = tree.find("errors")
        assert errors is not None
        assert any(touch.path.endswith("ingest.py") for touch in errors.files_touched)
        assert any(obs.tool == "Bash" and obs.is_error for obs in tree.root.observations)

        sidecar = build_sidecar()
        assert sidecar.name == "openai"
        store = SteeringStore(paths["workspace"] / ".steerdeck", ref.session_id, sidecar)
        policy = load_policy(paths["workspace"] / "steerdeck.yaml")
        # Force the keep-duckdb rule to propose the conflicting SQLite directive.
        for rule in policy.rules:
            if rule.id == "keep-duckdb":
                rule.directive = "use SQLite instead of DuckDB"
        supervisor = Supervisor(policy, store, SupervisorLog(store.state_dir, ref.session_id), sidecar)
        result = supervisor.run_once(tree)
        outcomes = {debate.rule_id: debate.outcome for debate in result.debates}
        assert outcomes["no-silent-fallback"] == "auto_settled"
        assert outcomes["keep-duckdb"] == "escalated"
        assert outcomes["leave-auth"] == "escalated"
        inbox = store.inbox_payloads()
        assert any("fallback" in item["instruction"] for item in inbox)
        assert all("SQLite" not in item["instruction"] for item in inbox)
        assert all("auth" not in item["instruction"] for item in inbox)
        duck = next(item for item in result.debates if item.rule_id == "keep-duckdb")
        assert duck.sidecar_verdict == "pushback"
        auth = next(item for item in result.debates if item.rule_id == "leave-auth")
        assert auth.sidecar_verdict == "accept"
        assert store.get(auth.directive_id).status == "accepted"
        assert store.get(auth.directive_id).escalated is True
    finally:
        httpd.shutdown()
        httpd.server_close()


def _walk(node: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [node]
    for child in node.get("children") or []:
        nodes.extend(_walk(child))
    return nodes


def test_new_subagent_file_appears_mid_run(tmp_path: Path) -> None:
    session = tmp_path / "sess.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess",
                "cwd": str(tmp_path),
                "message": {"role": "user", "content": "go"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(session)
    first = adapter.load(ref)
    assert {agent.node_id for agent in first.agents} == {"root"}
    fingerprint = adapter.fingerprint(ref)
    sub = tmp_path / "sess" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-late.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "sess",
                "agentId": "late",
                "isSidechain": True,
                "message": {"role": "user", "content": "nested work"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sub / "agent-late.meta.json").write_text(
        json.dumps({"agentId": "late", "description": "late", "spawnDepth": 1}),
        encoding="utf-8",
    )
    assert adapter.fingerprint(ref) != fingerprint
    second = adapter.load(ref)
    assert {agent.node_id for agent in second.agents} == {"root", "late"}
