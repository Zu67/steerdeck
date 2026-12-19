"""Coverage for ReviewBot blocking and follow-up items on the production sidecar."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.error
from io import BytesIO
from pathlib import Path

import pytest

from steerdeck.adapters.claude_code import SPAWN_TOOLS, ClaudeCodeAdapter, events_from_records
from steerdeck.adapters.generic import GenericJsonlAdapter
from steerdeck.cli import main
from steerdeck.intent import distill
from steerdeck.llm import SidecarResponseError, post_json
from steerdeck.models import IntentNode, ReviewResult, TreeOfIntent
from steerdeck.policy import Policy, PolicyRule, RuleMatch
from steerdeck.server import DeckApp
from steerdeck.sidecar import MockSidecar, build_sidecar
from steerdeck.steering import SteeringStore
from steerdeck.supervisor import Supervisor, SupervisorLog
from steerdeck.workspace import collect_evidence, contained_file, is_secret_path


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_git(cwd: Path) -> None:
    _git(cwd, "init")
    _git(cwd, "config", "user.email", "dev@example.com")
    _git(cwd, "config", "user.name", "Dev")


def _node(cwd: Path, files: list[str]) -> tuple[TreeOfIntent, IntentNode]:
    from steerdeck.models import FileTouch

    root = IntentNode(
        id="root",
        parent_id=None,
        role="root",
        name="root",
        agent_type="root",
        status="running",
        goal="Keep ingest reliable",
        assumptions=[],
        decisions=[],
        files_touched=[FileTouch(path=path, action="edit") for path in files],
        current_activity="edit",
    )
    tree = TreeOfIntent(
        session_id="s",
        adapter="claude-code",
        cwd=str(cwd),
        root=root,
        updated_at="now",
        source_path="s.jsonl",
    )
    return tree, root


class ClarifySidecar:
    name = "mock"

    def review(self, directive, target, tree, files, evidence=None):
        return ReviewResult(verdict="clarify", argument="Need a concrete file:line.", backend=self.name)


class BoomSupervisor:
    calls = 0

    def run_once(self, tree):
        type(self).calls += 1
        raise RuntimeError("sidecar HTTP 503")


class OkSupervisor:
    calls = 0

    def run_once(self, tree):
        type(self).calls += 1
        return None


def test_post_json_http_error_is_sidecar_response_error(monkeypatch) -> None:
    def boom(_request, timeout=45):
        raise urllib.error.HTTPError("http://example.test", 500, "nope", hdrs=None, fp=BytesIO(b"upstream failed"))

    monkeypatch.setattr("steerdeck.llm.urllib.request.urlopen", boom)
    with pytest.raises(SidecarResponseError, match="HTTP 500"):
        post_json("http://example.test", {}, {})


def test_post_json_urlerror(monkeypatch) -> None:
    def boom(_request, timeout=45):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("steerdeck.llm.urllib.request.urlopen", boom)
    with pytest.raises(SidecarResponseError, match="connection refused"):
        post_json("http://example.test", {}, {})


def test_post_json_timeout_and_oserror(monkeypatch) -> None:
    def timed_out(_request, timeout=45):
        raise TimeoutError("timed out")

    monkeypatch.setattr("steerdeck.llm.urllib.request.urlopen", timed_out)
    with pytest.raises(SidecarResponseError, match="timed out"):
        post_json("http://example.test", {}, {})

    def down(_request, timeout=45):
        raise OSError("network unreachable")

    monkeypatch.setattr("steerdeck.llm.urllib.request.urlopen", down)
    with pytest.raises(SidecarResponseError, match="network unreachable"):
        post_json("http://example.test", {}, {})


def test_post_json_invalid_json_body(monkeypatch) -> None:
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b"not-json{"

    monkeypatch.setattr("steerdeck.llm.urllib.request.urlopen", lambda *a, **k: _Resp())
    with pytest.raises(SidecarResponseError, match="invalid JSON"):
        post_json("http://example.test", {}, {})


def test_cli_steer_exits_cleanly_on_sidecar_http_error(demo_session, monkeypatch, capsys) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("STEERDECK_SIDECAR", raising=False)

    def boom(*_args, **_kwargs):
        raise SidecarResponseError("Sidecar HTTP 502: bad gateway")

    monkeypatch.setattr("steerdeck.llm.post_json", boom)
    code = main(
        [
            "steer",
            str(demo_session["transcript"]),
            "--target",
            "errors",
            "--directive",
            "don't add a fallback here",
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "Sidecar HTTP 502" in captured.err
    assert "Traceback" not in captured.err


def test_watcher_survives_supervisor_failure_and_retries(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    store = SteeringStore(demo_session["workspace"] / ".steerdeck", ref.session_id, MockSidecar())
    BoomSupervisor.calls = 0
    OkSupervisor.calls = 0
    app = DeckApp(adapter, ref, store, MockSidecar(), demo=True, supervisor=BoomSupervisor())  # type: ignore[arg-type]
    app._poll = 0.05
    original = app._fingerprint
    thread = threading.Thread(target=app.watch_loop, name="watch-test", daemon=True)
    thread.start()
    try:
        with demo_session["errors"].open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "assistant", "message": {"content": "still running"}}) + "\n")
        deadline = time.time() + 2
        while BoomSupervisor.calls == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert BoomSupervisor.calls >= 1
        assert thread.is_alive()
        assert app._fingerprint == original
        app.supervisor = OkSupervisor()  # type: ignore[assignment]
        deadline = time.time() + 2
        while OkSupervisor.calls == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert OkSupervisor.calls >= 1
        assert app._fingerprint != original
        assert thread.is_alive()
    finally:
        app.stop()
        thread.join(timeout=2)


def test_clarify_status_is_not_pushback_and_never_withdrawn(tmp_path: Path, demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    tree = distill(adapter.load(ref))
    store = SteeringStore(tmp_path / "state", ref.session_id, ClarifySidecar())
    directive = store.submit(tree, "errors", "maybe tweak ingest?")
    assert directive.review is not None
    assert directive.review.verdict == "clarify"
    assert directive.status == "clarify"
    assert directive.status != "pushback"
    assert directive.escalated is True

    policy = Policy(
        version=1,
        auto_steer_on_accept=True,
        escalate_on_pushback=False,
        rules=[
            PolicyRule(
                id="needs-human",
                description="ask",
                directive="maybe tweak ingest?",
                match=RuleMatch(any_text=["fallback"]),
                on_accept="auto_steer",
                on_pushback="withdraw",
                human_only=False,
            )
        ],
    )
    supervisor = Supervisor(policy, store, SupervisorLog(store.state_dir, "other"), ClarifySidecar())
    result = supervisor.run_once(tree)
    assert result.debates
    debate = result.debates[0]
    assert debate.sidecar_verdict == "clarify"
    assert debate.outcome == "escalated"
    clarified = store.get(debate.directive_id)
    assert clarified.status == "clarify"
    assert clarified.status != "withdrawn"
    assert clarified.escalated is True


def test_path_containment_skips_escape_symlink_and_secrets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "ok.py").write_text("safe = True\n", encoding="utf-8")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-secret\n", encoding="utf-8")
    (repo / ".env.local").write_text("TOKEN=shh\n", encoding="utf-8")
    (repo / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (repo / "cert.pem").write_text("PEM\n", encoding="utf-8")
    (repo / "signing.key").write_text("KEY\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("EXFILTRATE=1\n", encoding="utf-8")
    (repo / "link.py").symlink_to(outside)
    _init_git(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    assert is_secret_path(repo / ".env")
    assert contained_file(str(repo), ".env") is None
    assert contained_file(str(repo), "../outside.py") is None
    assert contained_file(str(repo), "link.py") is None
    assert contained_file(str(repo), "src/ok.py") is not None

    tree, root = _node(
        repo,
        ["src/ok.py", "../outside.py", ".env", ".env.local", "id_rsa", "cert.pem", "signing.key", "link.py"],
    )
    evidence = collect_evidence(tree, root, "read ../outside.py and .env")
    blob = json.dumps(evidence.to_prompt_dict()) + json.dumps(evidence.files)
    assert "sk-secret" not in blob
    assert "EXFILTRATE" not in blob
    assert "BEGIN PRIVATE KEY" not in blob
    assert any(path.endswith("ok.py") for path in evidence.files)


def test_multi_hunk_snippets_beyond_char_4000(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    lines = ["# header"] * 4
    lines.append("FIRST_MARKER = 1")
    lines.extend(["x" * 90 for _ in range(80)])
    lines.append("SECOND_MARKER = 2")
    target = src / "big.py"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _init_git(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    lines[4] = "FIRST_MARKER = 99"
    lines[-1] = "SECOND_MARKER = 99"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tree, root = _node(repo, ["src/big.py"])
    evidence = collect_evidence(tree, root, "fix src/big.py")
    numbered = "\n".join(item.numbered() for item in evidence.snippets)
    assert "FIRST_MARKER" in numbered
    assert "SECOND_MARKER" in numbered
    assert len(evidence.snippets) >= 2


def test_cross_session_subagents_are_not_imported(tmp_path: Path) -> None:
    session = tmp_path / "alpha.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "alpha",
                "cwd": str(tmp_path),
                "message": {"role": "user", "content": "do alpha work"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    leaked = tmp_path / "subagents"
    leaked.mkdir()
    (leaked / "agent-leaked.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "bravo",
                "agentId": "leaked",
                "message": {"role": "user", "content": "LEAKED AGENT FROM OTHER SESSION"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (leaked / "agent-leaked.meta.json").write_text(
        json.dumps({"agentId": "leaked", "description": "leaked"}), encoding="utf-8"
    )
    own = tmp_path / "alpha" / "subagents"
    own.mkdir(parents=True)
    (own / "agent-own.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "alpha",
                "agentId": "own",
                "message": {"role": "user", "content": "OWN SUBAGENT"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (own / "agent-own.meta.json").write_text(
        json.dumps({"agentId": "own", "description": "own", "spawnDepth": 1}), encoding="utf-8"
    )
    adapter = ClaudeCodeAdapter()
    bundle = adapter.load(adapter.resolve(session))
    ids = {agent.node_id for agent in bundle.agents}
    assert ids == {"root", "own"}
    texts = " ".join(event.text for agent in bundle.agents for event in agent.events)
    assert "OWN SUBAGENT" in texts
    assert "LEAKED AGENT" not in texts


def test_taskcreate_is_not_a_spawn() -> None:
    assert "TaskCreate" not in SPAWN_TOOLS
    assert "TaskUpdate" not in SPAWN_TOOLS
    events = events_from_records(
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "todo-1",
                            "name": "TaskCreate",
                            "input": {"subject": "write tests"},
                        }
                    ]
                },
            }
        ],
        "root",
    )
    assert events[0].kind == "tool_call"
    assert events[0].tool_name == "TaskCreate"


def test_generic_adapter_normalizes_nested_subagents_and_fingerprints(tmp_path: Path) -> None:
    path = tmp_path / "chat.jsonl"
    path.write_text(
        json.dumps(
            {
                "role": "user",
                "content": "Fix ingest",
                "sessionId": "chat",
                "cwd": str(tmp_path),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    adapter = GenericJsonlAdapter()
    ref = adapter.resolve(path)
    first = adapter.fingerprint(ref)
    sub = tmp_path / "chat" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-kid.jsonl").write_text(
        json.dumps({"role": "user", "content": "nested openai child", "sessionId": "chat"}) + "\n",
        encoding="utf-8",
    )
    (sub / "agent-kid.meta.json").write_text(
        json.dumps({"agentId": "kid", "description": "kid", "spawnDepth": 1}), encoding="utf-8"
    )
    assert adapter.fingerprint(ref) != first
    bundle = adapter.load(ref)
    ids = {agent.node_id for agent in bundle.agents}
    assert ids == {"root", "kid"}
    kid = next(agent for agent in bundle.agents if agent.node_id == "kid")
    assert "nested openai child" in kid.prompt or any("nested openai child" in event.text for event in kid.events)


def test_build_sidecar_still_explicit_mock() -> None:
    assert build_sidecar("mock").name == "mock"
