"""Robust JSONL readers for live, messy, append-only session logs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# A single JSONL record larger than this is almost certainly a runaway tool dump.
MAX_LINE_CHARS = 2_000_000


def read_jsonl(path: Path, *, max_line: int = MAX_LINE_CHARS) -> list[dict[str, Any]]:
    """Read an append-only JSONL transcript.

    Tolerates:
    - a partial last line written mid-flush (incomplete JSON)
    - malformed lines anywhere in the file
    - huge lines that would blow memory if parsed as tool output
    - missing files (returns [])
    """
    if not path.exists() or not path.is_file():
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) > max_line:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def clip_text(text: str, limit: int = 8000) -> str:
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 18].rstrip() + "\n...[truncated]..."


def clip_tool_input(data: dict[str, Any], limit: int = 4000) -> dict[str, Any]:
    clipped: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, str) and len(value) > limit:
            clipped[key] = value[: limit - 14].rstrip() + "…[truncated]"
        elif isinstance(value, list) and key in {"edits", "old_string", "new_string"}:
            clipped[key] = value[:20]
        else:
            clipped[key] = value
    return clipped
