"""Session adapters that turn vendor transcripts into a SessionBundle."""

from steerdeck.adapters.base import SessionAdapter
from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.adapters.generic import CursorAdapter, GenericJsonlAdapter
from steerdeck.adapters.registry import get_adapter, list_adapters, register_adapter

register_adapter(ClaudeCodeAdapter())
register_adapter(GenericJsonlAdapter())
register_adapter(CursorAdapter())

__all__ = [
    "ClaudeCodeAdapter",
    "CursorAdapter",
    "GenericJsonlAdapter",
    "SessionAdapter",
    "get_adapter",
    "list_adapters",
    "register_adapter",
]
