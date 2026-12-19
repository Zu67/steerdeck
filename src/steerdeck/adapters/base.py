"""Adapter interface. Cursor and Codex adapters plug in by implementing this."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from steerdeck.models import SessionBundle, SessionRef


class SessionAdapter(ABC):
    """Read a vendor session store and emit a normalized SessionBundle.

    Implementations should:
    - discover sessions under a root directory or an explicit transcript path
    - load the root agent plus nested subagents as AgentTranscript records
    - emit NormalizedEvent items (prompt, text, tool_call, tool_result, spawn)
    - fingerprint files so the live watcher can rebuild the tree on change
    """

    name: str

    @abstractmethod
    def discover(self, root: Path | None = None) -> list[SessionRef]:
        """Return sessions this adapter can load."""

    @abstractmethod
    def resolve(self, target: Path) -> SessionRef:
        """Resolve a user-supplied path to a session."""

    @abstractmethod
    def load(self, ref: SessionRef) -> SessionBundle:
        """Load the current transcript snapshot."""

    @abstractmethod
    def fingerprint(self, ref: SessionRef) -> str:
        """Return a cheap change token for live reload."""
