"""Tiny YAML subset loader for steerdeck policy files. No third-party deps."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def load_yaml(path: Path) -> Any:
    text = Path(path).read_text(encoding="utf-8")
    lines = []
    for raw in text.splitlines():
        stripped = raw.split("#", 1)[0].rstrip()
        if stripped.strip():
            lines.append(stripped)
    value, index = _parse_block(lines, 0, 0)
    if index != len(lines):
        raise ValueError(f"Could not parse YAML near: {lines[index]}")
    return value


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_block(lines: list[str], index: int, indent: int) -> tuple[Any, int]:
    if index >= len(lines):
        return {}, index
    if lines[index].lstrip().startswith("- "):
        return _parse_list(lines, index, indent)
    return _parse_map(lines, index, indent)


def _parse_map(lines: list[str], index: int, indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while index < len(lines):
        line = lines[index]
        current = _indent(line)
        if current < indent:
            break
        if current > indent:
            raise ValueError(f"Unexpected indent: {line}")
        if line.lstrip().startswith("- "):
            break
        if ":" not in line:
            raise ValueError(f"Expected key: value, got {line}")
        key, rest = line.lstrip().split(":", 1)
        key = key.strip()
        rest = rest.strip()
        index += 1
        if rest:
            result[key] = _scalar(rest)
            continue
        if index >= len(lines) or _indent(lines[index]) <= current:
            result[key] = {}
            continue
        child, index = _parse_block(lines, index, _indent(lines[index]))
        result[key] = child
    return result, index


def _parse_list(lines: list[str], index: int, indent: int) -> tuple[list[Any], int]:
    result: list[Any] = []
    while index < len(lines):
        line = lines[index]
        current = _indent(line)
        if current < indent:
            break
        if current > indent or not line.lstrip().startswith("- "):
            break
        item = line.lstrip()[2:].strip()
        index += 1
        if item and ":" in item and not item.startswith(("'", '"')):
            key, rest = item.split(":", 1)
            mapping: dict[str, Any] = {key.strip(): _scalar(rest.strip()) if rest.strip() else {}}
            if index < len(lines) and _indent(lines[index]) > current:
                nested, index = _parse_map(lines, index, _indent(lines[index]))
                mapping.update(nested)
            result.append(mapping)
            continue
        if item:
            result.append(_scalar(item))
            continue
        if index < len(lines) and _indent(lines[index]) > current:
            child, index = _parse_block(lines, index, _indent(lines[index]))
            result.append(child)
        else:
            result.append(None)
    return result, index


def _scalar(value: str) -> Any:
    if value in {"true", "True", "yes"}:
        return True
    if value in {"false", "False", "no"}:
        return False
    if value in {"null", "None", "~"}:
        return None
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part.strip()) for part in inner.split(",")]
    try:
        if "." in value:
            return float(value)
        return int(value)
    except ValueError:
        return value
