"""Shared domain models for adapters, intent trees, and steering."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

NodeStatus = Literal["running", "waiting", "done", "error", "idle"]
Verdict = Literal["accept", "pushback", "clarify"]
DirectiveStatus = Literal[
    "pending_review",
    "pushback",
    "clarify",
    "accepted",
    "settled",
    "withdrawn",
]


def _as_dict(obj: Any) -> Any:
    if hasattr(obj, "__dataclass_fields__"):
        return {key: _as_dict(value) for key, value in asdict(obj).items()}
    if isinstance(obj, list):
        return [_as_dict(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _as_dict(value) for key, value in obj.items()}
    return obj


@dataclass
class SessionRef:
    adapter: str
    session_id: str
    path: str
    cwd: str | None = None
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class NormalizedEvent:
    ts: str | None
    node_id: str
    kind: str
    text: str = ""
    tool_name: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    tool_use_id: str | None = None
    file_paths: list[str] = field(default_factory=list)
    is_error: bool = False
    spawn_tool_use_id: str | None = None
    stop_reason: str | None = None
    parent_uuid: str | None = None
    session_id: str | None = None
    is_sidechain: bool = False
    uuid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class AgentTranscript:
    node_id: str
    parent_id: str | None
    name: str
    agent_type: str | None
    spawn_depth: int
    finished: bool
    prompt: str
    events: list[NormalizedEvent]
    path: str
    tool_use_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class SessionBundle:
    ref: SessionRef
    cwd: str | None
    agents: list[AgentTranscript]

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class Decision:
    text: str
    ts: str | None = None
    source: str = "transcript"

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class FileTouch:
    path: str
    action: str
    ts: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class Alert:
    level: Literal["info", "warn", "drift"]
    text: str

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class CommandObservation:
    """Recent tool/command output distilled from the live session log."""

    tool: str
    command: str = ""
    output: str = ""
    is_error: bool = False
    ts: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class IntentNode:
    id: str
    parent_id: str | None
    role: Literal["root", "subagent"]
    name: str
    agent_type: str | None
    status: NodeStatus
    goal: str
    assumptions: list[str]
    decisions: list[Decision]
    files_touched: list[FileTouch]
    current_activity: str
    alerts: list[Alert] = field(default_factory=list)
    children: list[IntentNode] = field(default_factory=list)
    last_updated: str | None = None
    spawn_prompt: str | None = None
    observations: list[CommandObservation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    def walk(self) -> list[IntentNode]:
        nodes = [self]
        for child in self.children:
            nodes.extend(child.walk())
        return nodes

    def find(self, node_id: str) -> IntentNode | None:
        if self.id == node_id:
            return self
        for child in self.children:
            found = child.find(node_id)
            if found:
                return found
        return None


@dataclass
class TreeOfIntent:
    session_id: str
    adapter: str
    cwd: str | None
    root: IntentNode
    updated_at: str
    source_path: str

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)

    def find(self, node_id: str) -> IntentNode | None:
        if node_id in {"root", self.root.id}:
            return self.root
        return self.root.find(node_id)


@dataclass
class Evidence:
    kind: str
    ref: str
    quote: str

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)


@dataclass
class Citation:
    """Grounded file:line pointer produced by the sidecar reviewer."""

    file: str
    line: int | None = None
    excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "excerpt": self.excerpt}


@dataclass
class ReviewResult:
    verdict: Verdict
    argument: str
    evidence: list[Evidence] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    suggested_revision: str | None = None
    suggested_directive: str | None = None
    backend: str = "mock"

    @property
    def rationale(self) -> str:
        return self.argument

    def to_dict(self) -> dict[str, Any]:
        payload = _as_dict(self)
        payload["rationale"] = self.argument
        if not payload.get("suggested_directive") and self.suggested_revision:
            payload["suggested_directive"] = self.suggested_revision
        return payload


@dataclass
class Directive:
    id: str
    session_id: str
    target_node_id: str
    text: str
    status: DirectiveStatus
    created_at: str
    review: ReviewResult | None = None
    settled_at: str | None = None
    delivered_at: str | None = None
    revision_of: str | None = None
    source: str = "human"
    rule_id: str | None = None
    escalated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _as_dict(self)
