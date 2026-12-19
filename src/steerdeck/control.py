"""Shared machine-readable inspect / steer / review operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from steerdeck.adapters import get_adapter
from steerdeck.intent import distill
from steerdeck.models import TreeOfIntent
from steerdeck.sidecar import build_sidecar
from steerdeck.steering import SteeringStore, default_state_dir
from steerdeck.supervisor import SupervisorLog, load_supervisor_snapshot


class SessionControl:
    def __init__(
        self,
        session: Path | str | None = None,
        adapter_name: str = "claude-code",
        sidecar_name: str | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.adapter = get_adapter(adapter_name)
        self.ref = self._resolve(session)
        self.sidecar = build_sidecar(sidecar_name)
        self.state_dir = Path(state_dir) if state_dir else default_state_dir(self.ref.cwd)
        self.store = SteeringStore(self.state_dir, self.ref.session_id, self.sidecar)

    def tree(self) -> TreeOfIntent:
        return distill(self.adapter.load(self.ref))

    def inspect(self) -> dict[str, Any]:
        tree = self.tree()
        alerts = []
        for node in tree.root.walk():
            for alert in node.alerts:
                alerts.append(
                    {
                        "node_id": node.id,
                        "name": node.name,
                        "level": alert.level,
                        "text": alert.text,
                    }
                )
        return {
            "session_id": tree.session_id,
            "adapter": tree.adapter,
            "cwd": tree.cwd,
            "tree": tree.to_dict(),
            "alerts": alerts,
            "directives": [item.to_dict() for item in self.store.list()],
            "inbox": self.store.inbox_payloads(),
            "supervisor": load_supervisor_snapshot(self.state_dir, self.ref.session_id),
            "sidecar": self.sidecar.name,
        }

    def steer(self, target: str, directive: str, source: str = "agent") -> dict[str, Any]:
        item = self.store.submit(self.tree(), target, directive, source=source)
        return item.to_dict()

    def review(self, directive_id: str, action: str, text: str | None = None) -> dict[str, Any]:
        if action == "confirm":
            item = self.store.confirm(directive_id)
        elif action == "withdraw":
            item = self.store.withdraw(directive_id)
        elif action == "revise":
            if not text:
                raise ValueError("revise requires --text / directive text")
            item = self.store.revise(self.tree(), directive_id, text)
        else:
            raise ValueError(f"Unknown review action {action!r}")
        outcome = {
            "confirm": "human_confirmed",
            "withdraw": "human_withdrawn",
            "revise": "human_revised",
        }[action]
        SupervisorLog(self.state_dir, self.ref.session_id).mark_outcome(directive_id, outcome)
        return item.to_dict()

    def _resolve(self, session: Path | str | None):
        if session:
            return self.adapter.resolve(Path(session))
        refs = self.adapter.discover()
        if not refs:
            raise FileNotFoundError("No Claude Code sessions found. Pass a transcript path.")
        return refs[0]
