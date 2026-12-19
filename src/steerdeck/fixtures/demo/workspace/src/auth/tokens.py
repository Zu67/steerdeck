"""Session tokens. Out of scope for the ingest refactor."""

from __future__ import annotations


def mint_token(subject: str) -> str:
    return f"tok_{subject}"
