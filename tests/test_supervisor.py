from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.demo import complete_fixture, materialize_demo, plant_supervisor_signals
from steerdeck.intent import distill
from steerdeck.policy import load_policy
from steerdeck.sidecar import MockSidecar
from steerdeck.steering import SteeringStore
from steerdeck.supervisor import Supervisor, SupervisorLog


def _ready(tmp_path: Path):
    paths = materialize_demo(tmp_path / "demo")
    cwd = str(paths["workspace"].resolve())
    complete_fixture(paths, cwd)
    plant_supervisor_signals(paths, cwd)
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(paths["transcript"])
    tree = distill(adapter.load(ref))
    policy = load_policy(paths["workspace"] / "steerdeck.yaml")
    store = SteeringStore(paths["workspace"] / ".steerdeck", ref.session_id, MockSidecar())
    supervisor = Supervisor(policy, store, SupervisorLog(store.state_dir, ref.session_id), MockSidecar())
    return paths, store, supervisor, tree


def test_supervisor_auto_steers_accept_and_escalates_human_only(tmp_path: Path) -> None:
    paths, store, supervisor, tree = _ready(tmp_path)
    result = supervisor.run_once(tree)
    outcomes = {debate.rule_id: debate.outcome for debate in result.debates}
    assert outcomes["no-silent-fallback"] == "auto_settled"
    assert outcomes["keep-duckdb"] == "auto_settled"
    assert outcomes["leave-auth"] == "escalated"
    inbox = store.inbox_payloads()
    instructions = {item["instruction"] for item in inbox}
    assert any("fallback" in text for text in instructions)
    assert any("DuckDB" in text for text in instructions)
    assert not any("auth" in text for text in instructions)
    # Second pass is idempotent.
    again = supervisor.run_once(tree)
    assert again.debates == []


def test_supervisor_escalates_sidecar_pushback(tmp_path: Path) -> None:
    paths, store, supervisor, tree = _ready(tmp_path)
    policy = load_policy(paths["workspace"] / "steerdeck.yaml")
    for rule in policy.rules:
        if rule.id == "keep-duckdb":
            rule.directive = "use SQLite instead of DuckDB"
    supervisor.policy = policy
    result = supervisor.run_once(tree)
    debate = next(item for item in result.debates if item.rule_id == "keep-duckdb")
    assert debate.sidecar_verdict == "pushback"
    assert debate.outcome == "escalated"
    directive = store.get(debate.directive_id)
    assert directive.status == "pushback"
    assert directive.escalated is True
    assert store.inbox_payloads() == [] or all(
        "SQLite" not in item["instruction"] for item in store.inbox_payloads()
    )
