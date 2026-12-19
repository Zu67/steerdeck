"""Declarative taste/architecture policy for the supervisor."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from steerdeck.models import IntentNode, TreeOfIntent
from steerdeck.yaml_lite import load_yaml

OnAccept = Literal["auto_steer", "human_only"]
OnPushback = Literal["escalate", "withdraw"]


@dataclass
class RuleMatch:
    any_text: list[str] = field(default_factory=list)
    files_contain: list[str] = field(default_factory=list)
    alert_level: str | None = None
    tree_text: list[str] = field(default_factory=list)


@dataclass
class PolicyRule:
    id: str
    description: str
    directive: str
    match: RuleMatch
    target: str = "auto"
    on_accept: OnAccept = "auto_steer"
    on_pushback: OnPushback = "escalate"
    human_only: bool = False


@dataclass
class Policy:
    version: int
    auto_steer_on_accept: bool
    escalate_on_pushback: bool
    rules: list[PolicyRule]
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "escalation": {
                "auto_steer_on_accept": self.auto_steer_on_accept,
                "escalate_on_pushback": self.escalate_on_pushback,
            },
            "rules": [
                {
                    "id": rule.id,
                    "description": rule.description,
                    "directive": rule.directive,
                    "target": rule.target,
                    "on_accept": rule.on_accept,
                    "on_pushback": rule.on_pushback,
                    "human_only": rule.human_only,
                }
                for rule in self.rules
            ],
            "path": self.path,
        }


@dataclass
class RuleHit:
    rule: PolicyRule
    node: IntentNode
    reason: str


def default_policy_path(cwd: Path | None = None) -> Path:
    return (cwd or Path.cwd()) / "steerdeck.yaml"


def load_policy(path: Path) -> Policy:
    raw = load_yaml(path)
    if not isinstance(raw, dict):
        raise ValueError(f"Policy file must be a mapping: {path}")
    escalation = raw.get("escalation") if isinstance(raw.get("escalation"), dict) else {}
    rules = [_parse_rule(item) for item in raw.get("rules") or [] if isinstance(item, dict)]
    if not rules:
        raise ValueError(f"Policy file has no rules: {path}")
    return Policy(
        version=int(raw.get("version") or 1),
        auto_steer_on_accept=bool(escalation.get("auto_steer_on_accept", True)),
        escalate_on_pushback=bool(escalation.get("escalate_on_pushback", True)),
        rules=rules,
        path=str(path),
    )


def find_policy(explicit: Path | None, cwd: Path | None = None) -> Path | None:
    if explicit:
        return Path(explicit)
    candidate = default_policy_path(cwd)
    return candidate if candidate.exists() else None


def match_rules(policy: Policy, tree: TreeOfIntent) -> list[RuleHit]:
    hits: list[RuleHit] = []
    tree_blob = _tree_blob(tree)
    for rule in policy.rules:
        if rule.match.tree_text and not _contains_any(tree_blob, rule.match.tree_text):
            continue
        nodes = tree.root.walk() if rule.target in {"auto", "any", ""} else [tree.find(rule.target)]
        for node in nodes:
            if node is None:
                continue
            reason = _node_matches(rule, node, tree_blob)
            if reason:
                hits.append(RuleHit(rule=rule, node=node, reason=reason))
                if rule.target == "auto":
                    break
    return hits


def _parse_rule(raw: dict[str, Any]) -> PolicyRule:
    match_raw = raw.get("match") if isinstance(raw.get("match"), dict) else {}
    on_accept = str(raw.get("on_accept") or "auto_steer")
    if raw.get("human_only"):
        on_accept = "human_only"
    if on_accept not in {"auto_steer", "human_only"}:
        raise ValueError(f"Invalid on_accept for rule {raw.get('id')}: {on_accept}")
    on_pushback = str(raw.get("on_pushback") or "escalate")
    if on_pushback not in {"escalate", "withdraw"}:
        raise ValueError(f"Invalid on_pushback for rule {raw.get('id')}: {on_pushback}")
    return PolicyRule(
        id=str(raw.get("id") or "rule"),
        description=str(raw.get("description") or raw.get("id") or "rule"),
        directive=str(raw.get("directive") or ""),
        match=RuleMatch(
            any_text=_string_list(match_raw.get("any_text")),
            files_contain=_string_list(match_raw.get("files_contain")),
            alert_level=str(match_raw["alert_level"]) if match_raw.get("alert_level") else None,
            tree_text=_string_list(match_raw.get("tree_text")),
        ),
        target=str(raw.get("target") or "auto"),
        on_accept=on_accept,  # type: ignore[arg-type]
        on_pushback=on_pushback,  # type: ignore[arg-type]
        human_only=bool(raw.get("human_only")),
    )


def _node_matches(rule: PolicyRule, node: IntentNode, tree_blob: str) -> str | None:
    blob = _node_blob(node)
    reasons: list[str] = []
    if rule.match.any_text:
        found = [item for item in rule.match.any_text if item.lower() in blob.lower()]
        if not found:
            return None
        reasons.append("text:" + ",".join(found))
    if rule.match.files_contain:
        paths = [touch.path for touch in node.files_touched]
        found = [item for item in rule.match.files_contain if any(item in path for path in paths)]
        if not found:
            return None
        reasons.append("files:" + ",".join(found))
    if rule.match.alert_level:
        if not any(alert.level == rule.match.alert_level for alert in node.alerts):
            return None
        reasons.append(f"alert:{rule.match.alert_level}")
    if rule.match.tree_text and not _contains_any(tree_blob, rule.match.tree_text):
        return None
    if not reasons and not rule.match.tree_text:
        return None
    if rule.match.tree_text:
        reasons.append("tree")
    return "; ".join(reasons) or "matched"


def _node_blob(node: IntentNode) -> str:
    return " ".join(
        [
            node.goal,
            node.current_activity,
            node.spawn_prompt or "",
            *node.assumptions,
            *[decision.text for decision in node.decisions],
            *[alert.text for alert in node.alerts],
            *[touch.path for touch in node.files_touched],
        ]
    )


def _tree_blob(tree: TreeOfIntent) -> str:
    return " ".join(_node_blob(node) for node in tree.root.walk())


def _contains_any(blob: str, needles: list[str]) -> bool:
    lower = blob.lower()
    return any(needle.lower() in lower for needle in needles)


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]
