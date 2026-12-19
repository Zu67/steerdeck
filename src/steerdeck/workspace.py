"""Workspace evidence collector: live git state, numbered snippets, command output."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from steerdeck.models import Citation, IntentNode, TreeOfIntent

MAX_FILES = 8
MAX_CHARS = 4000
MAX_DIFF_CHARS = 24_000
MAX_SNIPPET_LINES = 80
MAX_COMMANDS = 8
MAX_COMMAND_CHARS = 2000
MAX_FILE_READ = 2_000_000
PATH_RE = re.compile(r"(?:^|[\s`\"'(])([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)")
DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$", re.M)
DIFF_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
SECRET_SUFFIXES = (".pem", ".key")


@dataclass
class FileSnippet:
    path: str
    start_line: int
    end_line: int
    text: str

    def numbered(self) -> str:
        lines = self.text.splitlines()
        width = max(len(str(self.end_line)), 1)
        return "\n".join(f"{index:>{width}} | {line}" for index, line in enumerate(lines, self.start_line))

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "text": self.numbered(),
        }


@dataclass
class WorkspaceEvidence:
    git_status: str = ""
    git_diff: str = ""
    snippets: list[FileSnippet] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "git_status": self.git_status,
            "git_diff": self.git_diff,
            "snippets": [item.to_dict() for item in self.snippets],
            "recent_command_output": self.commands,
        }

    def numbered_corpus(self) -> dict[str, list[tuple[int, str]]]:
        corpus: dict[str, list[tuple[int, str]]] = {}
        for snippet in self.snippets:
            corpus.setdefault(snippet.path, [])
            for offset, line in enumerate(snippet.text.splitlines()):
                corpus[snippet.path].append((snippet.start_line + offset, line))
        for path, text in self.files.items():
            if path in corpus:
                continue
            corpus[path] = [(index, line) for index, line in enumerate(text.splitlines(), 1)]
        return corpus


def is_secret_path(path: Path) -> bool:
    name = path.name
    if name == ".env" or name.startswith(".env."):
        return True
    if name.startswith("id_rsa"):
        return True
    return name.endswith(SECRET_SUFFIXES)


def contained_file(cwd: str | None, rel: str) -> Path | None:
    """Return a file under cwd after resolving symlinks, or None if unsafe."""
    if not cwd or not rel:
        return None
    try:
        root = Path(cwd).resolve()
    except OSError:
        return None
    candidate = Path(rel)
    path = candidate if candidate.is_absolute() else root / rel
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if not resolved.is_relative_to(root):
        return None
    if is_secret_path(resolved):
        return None
    return resolved


def _read_contained(cwd: str | None, rel: str, *, max_chars: int | None = MAX_CHARS) -> str:
    resolved = contained_file(cwd, rel)
    if resolved is None:
        return ""
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if max_chars is not None and len(text) > max_chars:
        return text[:max_chars]
    return text


def read_relevant_files(cwd: str | None, paths: list[str]) -> dict[str, str]:
    if not cwd:
        return {}
    excerpts: dict[str, str] = {}
    for rel in paths:
        if len(excerpts) >= MAX_FILES:
            break
        text = _read_contained(cwd, rel, max_chars=MAX_CHARS)
        if text:
            excerpts[rel] = text
    return excerpts


def gather_files(tree: TreeOfIntent, target: IntentNode, directive: str = "") -> dict[str, str]:
    return collect_evidence(tree, target, directive).files


def collect_tree_paths(paths_by_node: list[list[str]]) -> list[str]:
    seen: list[str] = []
    for group in paths_by_node:
        for path in group:
            if path not in seen:
                seen.append(path)
    return seen


def collect_evidence(
    tree: TreeOfIntent,
    target: IntentNode,
    directive: str = "",
) -> WorkspaceEvidence:
    paths = _collect_paths(tree, target, directive)
    cwd = tree.cwd
    git_status, git_diff = _git_snapshot(cwd)
    for path in _paths_from_git(git_status, git_diff):
        if path not in paths:
            paths.append(path)
    files = read_relevant_files(cwd, paths)
    snippets = _snippets(cwd, paths, git_diff, files)
    commands = _command_payloads(tree, target)
    return WorkspaceEvidence(
        git_status=git_status,
        git_diff=_truncate(git_diff, MAX_DIFF_CHARS),
        snippets=snippets,
        commands=commands,
        files=files,
    )


def ground_citations(citations: list[Citation], evidence: WorkspaceEvidence) -> list[Citation]:
    """Fill missing line numbers when the excerpt appears in collected snippets."""
    corpus = evidence.numbered_corpus()
    grounded: list[Citation] = []
    for citation in citations:
        line = citation.line
        excerpt = (citation.excerpt or "").strip()
        path = citation.file
        if line is None and excerpt:
            match_path = path if path in corpus else _best_path(path, corpus)
            if match_path:
                needle = excerpt.splitlines()[0].strip()
                for lineno, text in corpus[match_path]:
                    if needle and needle in text.strip():
                        line = lineno
                        path = match_path
                        break
        grounded.append(Citation(file=path, line=line, excerpt=citation.excerpt))
    return grounded


def _collect_paths(tree: TreeOfIntent, target: IntentNode, directive: str) -> list[str]:
    paths: list[str] = []
    for touch in target.files_touched:
        if touch.path not in paths:
            paths.append(touch.path)
    for node in tree.root.walk():
        for touch in node.files_touched:
            if touch.path not in paths:
                paths.append(touch.path)
    for match in PATH_RE.findall(directive or ""):
        cleaned = match.strip("`'\"")
        if cleaned and cleaned not in paths:
            paths.append(cleaned)
    return paths[: MAX_FILES * 2]


def _git_snapshot(cwd: str | None) -> tuple[str, str]:
    if not cwd or not _is_git_repo(cwd):
        return "", ""
    status = _run_git(cwd, ["status", "--short"])
    unstaged = _run_git(cwd, ["diff", "--no-color", "--unified=3"])
    staged = _run_git(cwd, ["diff", "--cached", "--no-color", "--unified=3"])
    parts: list[str] = []
    if unstaged.strip():
        parts.append("# unstaged\n" + unstaged.rstrip())
    if staged.strip():
        parts.append("# staged\n" + staged.rstrip())
    return status.strip(), "\n\n".join(parts)


def _is_git_repo(cwd: str) -> bool:
    root = Path(cwd)
    if (root / ".git").exists():
        return True
    probe = _run_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    return probe.strip() == "true"


def _run_git(cwd: str, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return proc.stdout or ""
    return proc.stdout or ""


def _paths_from_git(status: str, diff: str) -> list[str]:
    found: list[str] = []
    for line in status.splitlines():
        path = line[3:].strip() if len(line) > 3 else ""
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path and path not in found:
            found.append(path)
    for match in DIFF_FILE_RE.findall(diff or ""):
        if match not in found:
            found.append(match)
    return found


def _snippets(
    cwd: str | None,
    paths: list[str],
    git_diff: str,
    files: dict[str, str],
) -> list[FileSnippet]:
    hunks = _hunks_by_file(git_diff)
    snippets: list[FileSnippet] = []
    for path in paths:
        if len(snippets) >= MAX_FILES:
            break
        # Read the full file (capped) before slicing hunk windows. Truncating to
        # MAX_CHARS first would drop changes that live further down the file.
        text = _read_contained(cwd, path, max_chars=MAX_FILE_READ)
        if not text:
            text = files.get(path) or ""
        if not text:
            continue
        lines = text.splitlines()
        ranges = hunks.get(path) or hunks.get(_basename_key(path))
        if ranges:
            for start, end in _merge_ranges(ranges):
                if len(snippets) >= MAX_FILES:
                    break
                window_start = max(1, start - 3)
                window_end = min(len(lines), max(end + 3, window_start))
                window = lines[window_start - 1 : window_end]
                if not window:
                    continue
                snippets.append(
                    FileSnippet(
                        path=path,
                        start_line=window_start,
                        end_line=window_start + len(window) - 1,
                        text="\n".join(window),
                    )
                )
            continue
        clipped = lines[:MAX_SNIPPET_LINES]
        snippets.append(
            FileSnippet(path=path, start_line=1, end_line=len(clipped), text="\n".join(clipped)[:MAX_CHARS])
        )
    return snippets


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 4:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _hunks_by_file(diff: str) -> dict[str, list[tuple[int, int]]]:
    current = ""
    hunks: dict[str, list[tuple[int, int]]] = {}
    for line in (diff or "").splitlines():
        file_match = re.match(r"^\+\+\+ b/(.+)$", line)
        if file_match:
            current = file_match.group(1)
            continue
        hunk_match = DIFF_HUNK_RE.match(line)
        if hunk_match and current:
            start = int(hunk_match.group(2))
            count = int(hunk_match.group(3) or "1")
            hunks.setdefault(current, []).append((start, start + max(count, 1) - 1))
    return hunks


def _basename_key(path: str) -> str:
    return Path(path).name


def _command_payloads(tree: TreeOfIntent, target: IntentNode) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    nodes = [target, *tree.root.walk()]
    seen: set[tuple[str, str]] = set()
    for node in nodes:
        for obs in node.observations:
            key = (obs.tool, obs.command or obs.output[:80])
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "tool": obs.tool,
                    "command": obs.command,
                    "is_error": obs.is_error,
                    "output": (obs.output or "")[:MAX_COMMAND_CHARS],
                }
            )
            if len(items) >= MAX_COMMANDS:
                return items
    return items


def _best_path(path: str, corpus: dict[str, list[tuple[int, str]]]) -> str | None:
    if not path:
        return None
    base = Path(path).name
    for candidate in corpus:
        if candidate == path or candidate.endswith(path) or Path(candidate).name == base:
            return candidate
    return None


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut + "\n... [truncated]"
