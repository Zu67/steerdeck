from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.demo import complete_fixture, materialize_demo, plant_supervisor_signals
from steerdeck.intent import distill
from steerdeck.policy import load_policy, match_rules
from steerdeck.yaml_lite import load_yaml


def test_demo_policy_parses_and_matches(tmp_path: Path) -> None:
    paths = materialize_demo(tmp_path / "demo")
    cwd = str(paths["workspace"].resolve())
    complete_fixture(paths, cwd)
    plant_supervisor_signals(paths, cwd)
    policy = load_policy(paths["workspace"] / "steerdeck.yaml")
    assert {rule.id for rule in policy.rules} == {
        "no-silent-fallback",
        "keep-duckdb",
        "leave-auth",
    }
    tree = distill(ClaudeCodeAdapter().load(ClaudeCodeAdapter().resolve(paths["transcript"])))
    hits = match_rules(policy, tree)
    matched = {(hit.rule.id, hit.node.id) for hit in hits}
    assert ("no-silent-fallback", "errors") in matched
    assert ("keep-duckdb", "schema") in matched
    assert ("leave-auth", "errors") in matched


def test_yaml_lite_inline_list(tmp_path: Path) -> None:
    path = tmp_path / "p.yaml"
    path.write_text("match:\n  any_text: [fallback, SQLite]\nflag: true\n", encoding="utf-8")
    data = load_yaml(path)
    assert data["match"]["any_text"] == ["fallback", "SQLite"]
    assert data["flag"] is True
