"""Autonomous supervisor: watch the tree, draft steering, run the sidecar loop."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steerdeck.models import TreeOfIntent
from steerdeck.policy import Policy, RuleHit, match_rules
from steerdeck.sidecar import Sidecar, _post_json
from steerdeck.steering import SteeringStore, utcnow


@dataclass
class Debate:
    id: str
    rule_id: str
    node_id: str
    directive_id: str
    supervisor_argument: str
    sidecar_verdict: str
    sidecar_argument: str
    outcome: str
    created_at: str
    directive: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "node_id": self.node_id,
            "directive_id": self.directive_id,
            "supervisor_argument": self.supervisor_argument,
            "sidecar_verdict": self.sidecar_verdict,
            "sidecar_argument": self.sidecar_argument,
            "outcome": self.outcome,
            "created_at": self.created_at,
            "directive": self.directive,
        }


@dataclass
class SupervisorPass:
    hits: list[dict[str, Any]] = field(default_factory=list)
    debates: list[Debate] = field(default_factory=list)
    settled: list[str] = field(default_factory=list)
    escalated: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hits": self.hits,
            "debates": [item.to_dict() for item in self.debates],
            "settled": self.settled,
            "escalated": self.escalated,
        }


class SupervisorLog:
    def __init__(self, state_dir: Path, session_id: str) -> None:
        self.path = Path(state_dir) / "supervisor" / session_id / "debates.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._debates: list[Debate] = []
        self._load()

    def list(self) -> list[Debate]:
        return list(self._debates)

    def add(self, debate: Debate) -> None:
        self._debates.append(debate)
        self._persist()

    def seen_keys(self) -> set[tuple[str, str]]:
        return {(item.rule_id, item.node_id) for item in self._debates}

    def mark_outcome(self, directive_id: str, outcome: str) -> None:
        changed = False
        for debate in self._debates:
            if debate.directive_id == directive_id:
                debate.outcome = outcome
                changed = True
        if changed:
            self._persist()

    def _persist(self) -> None:
        payload = [item.to_dict() for item in self._debates]
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, list):
            return
        for item in raw:
            if isinstance(item, dict) and item.get("id"):
                self._debates.append(
                    Debate(
                        id=str(item["id"]),
                        rule_id=str(item.get("rule_id") or ""),
                        node_id=str(item.get("node_id") or ""),
                        directive_id=str(item.get("directive_id") or ""),
                        supervisor_argument=str(item.get("supervisor_argument") or ""),
                        sidecar_verdict=str(item.get("sidecar_verdict") or ""),
                        sidecar_argument=str(item.get("sidecar_argument") or ""),
                        outcome=str(item.get("outcome") or ""),
                        created_at=str(item.get("created_at") or ""),
                        directive=str(item.get("directive") or ""),
                    )
                )


def default_supervisor_backend() -> str:
    explicit = os.environ.get("STEERDECK_SUPERVISOR", "").strip().lower()
    if explicit:
        return explicit
    return "mock"


class Supervisor:
    def __init__(
        self,
        policy: Policy,
        store: SteeringStore,
        log: SupervisorLog,
        sidecar: Sidecar,
        backend: str | None = None,
    ) -> None:
        self.policy = policy
        self.store = store
        self.log = log
        self.sidecar = sidecar
        self.backend = (backend or default_supervisor_backend()).lower()

    def run_once(self, tree: TreeOfIntent) -> SupervisorPass:
        result = SupervisorPass()
        seen = self.log.seen_keys()
        hits = match_rules(self.policy, tree)
        drafts = self._draft(tree, hits)
        for hit, directive_text, argument in drafts:
            key = (hit.rule.id, hit.node.id)
            result.hits.append(
                {
                    "rule_id": hit.rule.id,
                    "node_id": hit.node.id,
                    "reason": hit.reason,
                    "directive": directive_text,
                }
            )
            if key in seen:
                continue
            directive = self.store.submit(
                tree,
                hit.node.id,
                directive_text,
                source="supervisor",
                rule_id=hit.rule.id,
            )
            review = directive.review
            verdict = review.verdict if review else "pushback"
            sidecar_argument = review.argument if review else "Sidecar returned no review."
            outcome = self._resolve(hit, directive.id, verdict)
            debate = Debate(
                id=uuid.uuid4().hex[:12],
                rule_id=hit.rule.id,
                node_id=hit.node.id,
                directive_id=directive.id,
                supervisor_argument=argument,
                sidecar_verdict=verdict,
                sidecar_argument=sidecar_argument,
                outcome=outcome,
                created_at=utcnow(),
                directive=directive_text,
            )
            self.log.add(debate)
            seen.add(key)
            result.debates.append(debate)
            if outcome == "auto_settled":
                result.settled.append(directive.id)
            elif outcome == "escalated":
                result.escalated.append(directive.id)
        return result

    def _resolve(self, hit: RuleHit, directive_id: str, verdict: str) -> str:
        rule = hit.rule
        if verdict == "accept":
            auto = (
                self.policy.auto_steer_on_accept
                and rule.on_accept == "auto_steer"
                and not rule.human_only
            )
            if auto:
                self.store.confirm(directive_id)
                return "auto_settled"
            self.store.mark_escalated(directive_id)
            return "escalated"
        if rule.on_pushback == "withdraw" and not self.policy.escalate_on_pushback:
            self.store.withdraw(directive_id)
            return "withdrawn"
        self.store.mark_escalated(directive_id)
        return "escalated"

    def _draft(
        self, tree: TreeOfIntent, hits: list[RuleHit]
    ) -> list[tuple[RuleHit, str, str]]:
        if self.backend in {"mock", "local", "deterministic"}:
            return [
                (
                    hit,
                    hit.rule.directive,
                    f"Rule `{hit.rule.id}` ({hit.rule.description}) matched {hit.node.name}: {hit.reason}.",
                )
                for hit in hits
                if hit.rule.directive.strip()
            ]
        return self._llm_draft(tree, hits)

    def _llm_draft(
        self, tree: TreeOfIntent, hits: list[RuleHit]
    ) -> list[tuple[RuleHit, str, str]]:
        if not hits:
            return []
        prompt = {
            "policy": self.policy.to_dict(),
            "hits": [
                {
                    "rule_id": hit.rule.id,
                    "node_id": hit.node.id,
                    "reason": hit.reason,
                    "default_directive": hit.rule.directive,
                    "node": {
                        "goal": hit.node.goal,
                        "decisions": [d.text for d in hit.node.decisions],
                        "alerts": [a.text for a in hit.node.alerts],
                    },
                }
                for hit in hits
            ],
            "root_goal": tree.root.goal,
        }
        instruction = (
            "Draft one steering directive per hit. Return JSON: "
            '{"drafts":[{"rule_id","node_id","directive","argument"}]}. '
            "Keep each directive concrete and aligned with the matched taste rule.\n"
            + json.dumps(prompt)
        )
        try:
            payload = _call_supervisor_llm(self.backend, instruction)
        except Exception:
            payload = {}
        by_key = {
            (str(item.get("rule_id")), str(item.get("node_id"))): item
            for item in payload.get("drafts") or []
            if isinstance(item, dict)
        }
        drafted: list[tuple[RuleHit, str, str]] = []
        for hit in hits:
            item = by_key.get((hit.rule.id, hit.node.id), {})
            directive = str(item.get("directive") or hit.rule.directive)
            argument = str(
                item.get("argument")
                or f"Rule `{hit.rule.id}` matched {hit.node.name}: {hit.reason}."
            )
            if directive.strip():
                drafted.append((hit, directive, argument))
        return drafted


def _call_supervisor_llm(backend: str, instruction: str) -> dict[str, Any]:
    if backend == "anthropic":
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required for the anthropic supervisor.")
        model = os.environ.get("STEERDECK_ANTHROPIC_MODEL", "claude-sonnet-4-5")
        data = _post_json(
            "https://api.anthropic.com/v1/messages",
            {
                "model": model,
                "max_tokens": 800,
                "messages": [{"role": "user", "content": instruction}],
            },
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        text = ""
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text") or ""
        return _extract_json(text)
    if backend == "openai":
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required for the openai supervisor.")
        model = os.environ.get("STEERDECK_OPENAI_MODEL", "gpt-4.1-mini")
        data = _post_json(
            "https://api.openai.com/v1/chat/completions",
            {
                "model": model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "Draft steering directives as JSON only."},
                    {"role": "user", "content": instruction},
                ],
            },
            {"authorization": f"Bearer {api_key}", "content-type": "application/json"},
        )
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return _extract_json(str(text))
    raise ValueError(f"Unknown supervisor backend {backend!r}. Use mock, anthropic, or openai.")


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}
        return {}


def load_supervisor_snapshot(state_dir: Path, session_id: str) -> dict[str, Any]:
    log = SupervisorLog(state_dir, session_id)
    debates = [item.to_dict() for item in log.list()]
    return {
        "debates": debates,
        "escalated": [item for item in debates if item.get("outcome") == "escalated"],
        "auto_settled": [item for item in debates if item.get("outcome") == "auto_settled"],
    }
