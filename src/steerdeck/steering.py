"""Directive lifecycle and the settled-steering inbox."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from steerdeck.models import Citation, Directive, Evidence, ReviewResult, TreeOfIntent
from steerdeck.sidecar import Sidecar
from steerdeck.workspace import collect_evidence


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


class SteeringStore:
    def __init__(self, state_dir: Path, session_id: str, sidecar: Sidecar | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.session_id = session_id
        self.sidecar = sidecar
        self._lock = Lock()
        self._directives: dict[str, Directive] = {}
        self.session_dir = self.state_dir / "sessions" / session_id
        self.inbox_dir = self.state_dir / "inbox" / session_id
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    def list(self) -> list[Directive]:
        with self._lock:
            return sorted(self._directives.values(), key=lambda item: item.created_at)

    def get(self, directive_id: str) -> Directive:
        with self._lock:
            try:
                return self._directives[directive_id]
            except KeyError as exc:
                raise KeyError(f"Unknown directive {directive_id}") from exc

    def submit(
        self,
        tree: TreeOfIntent,
        target_node_id: str,
        text: str,
        *,
        source: str = "human",
        rule_id: str | None = None,
        escalated: bool = False,
    ) -> Directive:
        target = tree.find(target_node_id)
        if target is None:
            raise KeyError(f"Unknown target node {target_node_id}")
        if self.sidecar is None:
            from steerdeck.sidecar import build_sidecar

            self.sidecar = build_sidecar()
        evidence = collect_evidence(tree, target, text)
        review = self.sidecar.review(text, target, tree, evidence.files, evidence=evidence)
        status = _status_for_verdict(review.verdict)
        directive = Directive(
            id=uuid.uuid4().hex[:12],
            session_id=self.session_id,
            target_node_id=target.id,
            text=text.strip(),
            status=status,  # type: ignore[arg-type]
            created_at=utcnow(),
            review=review,
            source=source,
            rule_id=rule_id,
            escalated=escalated or review.verdict != "accept",
        )
        with self._lock:
            self._directives[directive.id] = directive
            self._persist_locked()
        return directive

    def confirm(self, directive_id: str) -> Directive:
        with self._lock:
            directive = self._require(directive_id)
            if directive.status not in {"accepted", "pushback", "clarify"}:
                raise ValueError(f"Cannot confirm directive in status {directive.status}")
            directive.status = "settled"
            directive.settled_at = utcnow()
            self._write_inbox_locked(directive)
            self._persist_locked()
            return directive

    def withdraw(self, directive_id: str) -> Directive:
        with self._lock:
            directive = self._require(directive_id)
            if directive.status == "settled":
                raise ValueError("Settled directives cannot be withdrawn from the inbox here.")
            directive.status = "withdrawn"
            self._persist_locked()
            return directive

    def revise(self, tree: TreeOfIntent, directive_id: str, text: str) -> Directive:
        with self._lock:
            original = self._require(directive_id)
            if original.status not in {"accepted", "pushback", "clarify"}:
                raise ValueError(f"Cannot revise directive in status {original.status}")
            original.status = "withdrawn"
            self._persist_locked()
        revised = self.submit(tree, original.target_node_id, text)
        revised.revision_of = original.id
        with self._lock:
            self._directives[revised.id] = revised
            self._persist_locked()
        return revised

    def mark_escalated(self, directive_id: str) -> Directive:
        with self._lock:
            directive = self._require(directive_id)
            directive.escalated = True
            self._persist_locked()
            return directive

    def pending_delivery(self, agent_id: str | None) -> list[Directive]:
        with self._lock:
            pending = []
            for directive in self._directives.values():
                if directive.status != "settled" or directive.delivered_at:
                    continue
                if _targets_agent(directive.target_node_id, agent_id):
                    pending.append(directive)
            return pending

    def mark_delivered(self, directive_ids: list[str]) -> None:
        now = utcnow()
        with self._lock:
            for directive_id in directive_ids:
                directive = self._directives.get(directive_id)
                if not directive:
                    continue
                directive.delivered_at = now
                inbox_file = self.inbox_dir / f"{directive.id}.json"
                if inbox_file.exists():
                    payload = json.loads(inbox_file.read_text(encoding="utf-8"))
                    payload["delivered_at"] = now
                    payload["status"] = "delivered"
                    inbox_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            self._persist_locked()

    def inbox_payloads(self) -> list[dict]:
        items = []
        for path in sorted(self.inbox_dir.glob("*.json")):
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return items

    def _require(self, directive_id: str) -> Directive:
        try:
            return self._directives[directive_id]
        except KeyError as exc:
            raise KeyError(f"Unknown directive {directive_id}") from exc

    def _persist_locked(self) -> None:
        path = self.session_dir / "directives.json"
        payload = [item.to_dict() for item in self._directives.values()]
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _write_inbox_locked(self, directive: Directive) -> None:
        payload = {
            "id": directive.id,
            "session_id": directive.session_id,
            "target_node_id": directive.target_node_id,
            "instruction": directive.text,
            "status": "pending_delivery",
            "settled_at": directive.settled_at,
            "review": directive.review.to_dict() if directive.review else None,
        }
        path = self.inbox_dir / f"{directive.id}.json"
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        log = self.inbox_dir / "settled.jsonl"
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")

    def _load(self) -> None:
        path = self.session_dir / "directives.json"
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            review = None
            if isinstance(item.get("review"), dict):
                review_data = item["review"]
                citations = []
                for item_c in review_data.get("citations") or []:
                    if not isinstance(item_c, dict):
                        continue
                    line_raw = item_c.get("line")
                    try:
                        line = int(line_raw) if line_raw is not None and str(line_raw).strip() != "" else None
                    except (TypeError, ValueError):
                        line = None
                    citations.append(
                        Citation(
                            file=str(item_c.get("file") or ""),
                            line=line,
                            excerpt=str(item_c.get("excerpt") or ""),
                        )
                    )
                review = ReviewResult(
                    verdict=review_data.get("verdict") or "accept",
                    argument=review_data.get("argument") or review_data.get("rationale") or "",
                    evidence=[
                        Evidence(
                            kind=e.get("kind") or "note",
                            ref=e.get("ref") or "",
                            quote=e.get("quote") or "",
                        )
                        for e in review_data.get("evidence") or []
                        if isinstance(e, dict)
                    ],
                    citations=citations,
                    suggested_revision=review_data.get("suggested_revision") or review_data.get("suggested_directive"),
                    suggested_directive=review_data.get("suggested_directive") or review_data.get("suggested_revision"),
                    backend=review_data.get("backend") or "mock",
                )
            directive = Directive(
                id=item["id"],
                session_id=item.get("session_id") or self.session_id,
                target_node_id=item.get("target_node_id") or "root",
                text=item.get("text") or "",
                status=item.get("status") or "pending_review",
                created_at=item.get("created_at") or utcnow(),
                review=review,
                settled_at=item.get("settled_at"),
                delivered_at=item.get("delivered_at"),
                revision_of=item.get("revision_of"),
                source=item.get("source") or "human",
                rule_id=item.get("rule_id"),
                escalated=bool(item.get("escalated")),
            )
            self._directives[directive.id] = directive


def _status_for_verdict(verdict: str) -> str:
    if verdict == "accept":
        return "accepted"
    if verdict == "clarify":
        return "clarify"
    return "pushback"


def _targets_agent(target_node_id: str, agent_id: str | None) -> bool:
    if agent_id:
        return target_node_id == agent_id
    return target_node_id in {"root", "", None}  # type: ignore[comparison-overlap]


def default_state_dir(cwd: str | None = None) -> Path:
    if cwd:
        return Path(cwd) / ".steerdeck"
    return Path.cwd() / ".steerdeck"
