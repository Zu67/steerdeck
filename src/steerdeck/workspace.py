"""Read a small slice of the workspace for sidecar evidence."""

from __future__ import annotations

from pathlib import Path

MAX_FILES = 6
MAX_CHARS = 4000


def read_relevant_files(cwd: str | None, paths: list[str]) -> dict[str, str]:
    if not cwd:
        return {}
    root = Path(cwd)
    excerpts: dict[str, str] = {}
    for rel in paths:
        if len(excerpts) >= MAX_FILES:
            break
        candidate = Path(rel)
        path = candidate if candidate.is_absolute() else root / rel
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        excerpts[rel] = text[:MAX_CHARS]
    return excerpts


def collect_tree_paths(paths_by_node: list[list[str]]) -> list[str]:
    seen: list[str] = []
    for group in paths_by_node:
        for path in group:
            if path not in seen:
                seen.append(path)
    return seen
