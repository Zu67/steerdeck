"""Sidecar reviewer: accept a directive or push back with evidence."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Protocol

from steerdeck.models import Evidence, IntentNode, ReviewResult, TreeOfIntent
from steerdeck.workspace import read_relevant_files

SQLITE_RE = re.compile(r"\bsqlite\b", re.I)
DUCKDB_RE = re.compile(r"\bduckdb\b", re.I)
FALLBACK_RE = re.compile(r"\bfallback\b", re.I)
AUTH_RE = re.compile(r"\bauth(?:/|\b)", re.I)
NEGATE_RE = re.compile(
    r"\b(don't|do not|dont|never|stop|remove|avoid|no silent|without a fallback|leave)\b",
    re.I,
)
REWRITE_AUTH_RE = re.compile(
    r"\b(rewrite|edit|change|clean up|touch|modify|update)\b.*\bauth",
    re.I,
)


class Sidecar(Protocol):
    name: str

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
    ) -> ReviewResult: ...


def default_backend() -> str:
    explicit = os.environ.get("STEERDECK_SIDECAR", "").strip().lower()
    if explicit:
        return explicit
    return "mock"


def build_sidecar(backend: str | None = None) -> Sidecar:
    name = (backend or default_backend()).lower()
    if name in {"mock", "local", "deterministic"}:
        return MockSidecar()
    if name == "anthropic":
        return AnthropicSidecar()
    if name == "openai":
        return OpenAISidecar()
    raise ValueError(f"Unknown sidecar backend {name!r}. Use mock, anthropic, or openai.")


def gather_files(tree: TreeOfIntent, target: IntentNode) -> dict[str, str]:
    paths = [touch.path for touch in target.files_touched]
    for node in tree.root.walk():
        for touch in node.files_touched:
            if touch.path not in paths:
                paths.append(touch.path)
    return read_relevant_files(tree.cwd, paths)


class MockSidecar:
    """Deterministic reviewer used by tests and the zero-credential demo."""

    name = "mock"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
    ) -> ReviewResult:
        text = directive.strip()
        blob = _node_blob(target)
        tree_blob = _tree_blob(tree)
        file_blob = "\n".join(files.values())

        if AUTH_RE.search(text) and (
            REWRITE_AUTH_RE.search(text) or (not NEGATE_RE.search(text) and "untouched" not in text.lower())
        ):
            if re.search(r"untouched|leave auth|keep auth", tree.root.goal, re.I) or AUTH_RE.search(
                tree.root.goal
            ):
                return ReviewResult(
                    verdict="pushback",
                    argument=(
                        "The root goal says auth/ stays untouched. Editing token or auth files "
                        "would widen the refactor past the engineer's original constraint."
                    ),
                    evidence=[
                        Evidence(kind="goal", ref=tree.root.id, quote=tree.root.goal),
                    ],
                    suggested_revision="Leave auth/ untouched and keep the change inside the ingest pipeline.",
                    backend=self.name,
                )

        if AUTH_RE.search(text) and NEGATE_RE.search(text):
            return ReviewResult(
                verdict="accept",
                argument="This matches the root constraint to leave auth/ untouched.",
                evidence=[Evidence(kind="goal", ref=tree.root.id, quote=tree.root.goal)],
                backend=self.name,
            )

        if SQLITE_RE.search(text) and (DUCKDB_RE.search(tree_blob) or DUCKDB_RE.search(file_blob)):
            quote = _decision_quote(tree, DUCKDB_RE) or _first_match(tree_blob, DUCKDB_RE) or "DuckDB"
            file_quote = _relevant_excerpt(
                files.get("src/normalize.py") or files.get("normalize.py") or "",
                DUCKDB_RE,
            )
            evidence = [
                Evidence(
                    kind="decision",
                    ref=_duckdb_node_id(tree),
                    quote=_clip_quote(quote),
                )
            ]
            if file_quote:
                evidence.append(
                    Evidence(
                        kind="file",
                        ref="src/normalize.py",
                        quote=file_quote,
                    )
                )
            return ReviewResult(
                verdict="pushback",
                argument=(
                    "The schema subagent already chose DuckDB for columnar nightly scans and "
                    "windowed aggregations. Switching to SQLite now would serialize those scans "
                    "and throw away the normalize path already written."
                ),
                evidence=evidence,
                suggested_revision=(
                    "Keep DuckDB for the nightly aggregation path. If you want SQLite, limit it "
                    "to a local metadata catalog and say so explicitly."
                ),
                backend=self.name,
            )

        if FALLBACK_RE.search(text) and NEGATE_RE.search(text):
            evidence = _fallback_evidence(target, files, blob)
            return ReviewResult(
                verdict="accept",
                argument=(
                    "Agreed. The targeted node is drifting toward a silent fallback that hides "
                    "parse failures. Reliable nightly loads need those failures to surface."
                ),
                evidence=evidence,
                backend=self.name,
            )

        if FALLBACK_RE.search(text) and not NEGATE_RE.search(text):
            return ReviewResult(
                verdict="pushback",
                argument=(
                    "Adding a fallback would hide ingest failures. The run's reliability goal "
                    "depends on parse errors stopping the load, not returning an empty frame."
                ),
                evidence=_fallback_evidence(target, files, blob),
                suggested_revision="Don't add a fallback here; fail the load and report the bad rows.",
                backend=self.name,
            )

        reverse = _reverses_decision(text, target)
        if reverse:
            return ReviewResult(
                verdict="pushback",
                argument=(
                    f"This directive reverses an active decision on {target.name}: {reverse}. "
                    "Confirm only if you intend to unwind that work."
                ),
                evidence=[Evidence(kind="decision", ref=target.id, quote=reverse)],
                suggested_revision=None,
                backend=self.name,
            )

        return ReviewResult(
            verdict="accept",
            argument=(
                f"No conflict found with {target.name}'s current goal, assumptions, or files. "
                "Clear to steer at the next safe point."
            ),
            evidence=[Evidence(kind="goal", ref=target.id, quote=target.goal)],
            backend=self.name,
        )


class AnthropicSidecar:
    name = "anthropic"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
    ) -> ReviewResult:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is required for the anthropic sidecar.")
        model = os.environ.get("STEERDECK_ANTHROPIC_MODEL", "claude-sonnet-4-5")
        payload = {
            "model": model,
            "max_tokens": 800,
            "messages": [{"role": "user", "content": _review_prompt(directive, target, tree, files)}],
        }
        data = _post_json(
            "https://api.anthropic.com/v1/messages",
            payload,
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        text = ""
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text") or ""
        return _parse_review(text, backend=self.name)


class OpenAISidecar:
    name = "openai"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
    ) -> ReviewResult:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is required for the openai sidecar.")
        model = os.environ.get("STEERDECK_OPENAI_MODEL", "gpt-4.1-mini")
        payload = {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": "You are a sidecar reviewer for coding-agent steering. Reply with JSON only.",
                },
                {"role": "user", "content": _review_prompt(directive, target, tree, files)},
            ],
        }
        data = _post_json(
            "https://api.openai.com/v1/chat/completions",
            payload,
            {"authorization": f"Bearer {api_key}", "content-type": "application/json"},
        )
        text = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
            if isinstance(data, dict)
            else ""
        )
        return _parse_review(str(text or ""), backend=self.name)


def _review_prompt(
    directive: str, target: IntentNode, tree: TreeOfIntent, files: dict[str, str]
) -> str:
    summary = {
        "directive": directive,
        "target": target.to_dict(),
        "root_goal": tree.root.goal,
        "tree": [
            {
                "id": node.id,
                "name": node.name,
                "goal": node.goal,
                "assumptions": node.assumptions,
                "decisions": [d.text for d in node.decisions],
                "files": [f.path for f in node.files_touched],
                "alerts": [a.text for a in node.alerts],
                "status": node.status,
            }
            for node in tree.root.walk()
        ],
        "files": {path: text[:1500] for path, text in files.items()},
    }
    return (
        "Evaluate this executive directive against the live coding-agent run.\n"
        "Return JSON with keys: verdict (accept|pushback), argument, evidence "
        "(list of {kind, ref, quote}), suggested_revision (string or null).\n"
        "Push back only with a concrete argument citing the run or codebase. "
        "Accept when the directive is consistent with the goal and evidence.\n\n"
        + json.dumps(summary, indent=2)
    )


def _parse_review(text: str, backend: str) -> ReviewResult:
    payload = _extract_json(text)
    if not payload:
        return ReviewResult(
            verdict="pushback",
            argument="Sidecar could not parse the model response. Revise or retry the directive.",
            backend=backend,
        )
    verdict = payload.get("verdict")
    if verdict not in {"accept", "pushback"}:
        verdict = "pushback"
    evidence = []
    for item in payload.get("evidence") or []:
        if isinstance(item, dict):
            evidence.append(
                Evidence(
                    kind=str(item.get("kind") or "note"),
                    ref=str(item.get("ref") or ""),
                    quote=str(item.get("quote") or ""),
                )
            )
    revision = payload.get("suggested_revision")
    return ReviewResult(
        verdict=verdict,  # type: ignore[arg-type]
        argument=str(payload.get("argument") or "No argument provided."),
        evidence=evidence,
        suggested_revision=str(revision) if revision else None,
        backend=backend,
    )


def _extract_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Sidecar HTTP {exc.code}: {detail}") from exc
    data = json.loads(body)
    if not isinstance(data, dict):
        raise RuntimeError("Sidecar returned a non-object JSON body.")
    return data


def _node_blob(node: IntentNode) -> str:
    return " ".join(
        [node.goal, node.current_activity, *node.assumptions, *[d.text for d in node.decisions]]
    )


def _tree_blob(tree: TreeOfIntent) -> str:
    return " ".join(_node_blob(node) for node in tree.root.walk())


def _fallback_evidence(target: IntentNode, files: dict[str, str], blob: str) -> list[Evidence]:
    evidence: list[Evidence] = []
    for decision in target.decisions:
        if FALLBACK_RE.search(decision.text) or re.search(r"empty", decision.text, re.I):
            evidence.append(Evidence(kind="decision", ref=target.id, quote=decision.text))
    if FALLBACK_RE.search(blob) and not evidence:
        evidence.append(Evidence(kind="transcript", ref=target.id, quote=_clip_quote(blob)))
    for path, text in files.items():
        excerpt = _relevant_excerpt(text, FALLBACK_RE) or _relevant_excerpt(
            text, re.compile(r"except .*:|return \[\]|silent fallback", re.I)
        )
        if excerpt:
            evidence.append(Evidence(kind="file", ref=path, quote=excerpt))
            break
    if not evidence:
        evidence.append(Evidence(kind="goal", ref=target.id, quote=target.goal))
    return evidence[:4]


def _reverses_decision(directive: str, target: IntentNode) -> str | None:
    match = re.search(r"\b(?:instead of|rather than|replace)\s+([A-Za-z0-9_./-]+)", directive, re.I)
    if not match:
        return None
    old = match.group(1)
    for decision in target.decisions:
        if re.search(rf"\b{re.escape(old)}\b", decision.text, re.I):
            return decision.text
    return None


def _duckdb_node_id(tree: TreeOfIntent) -> str:
    for node in tree.root.walk():
        if DUCKDB_RE.search(_node_blob(node)):
            return node.id
    return tree.root.id


def _first_match(text: str, pattern: re.Pattern[str]) -> str | None:
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()
    match = pattern.search(text)
    return match.group(0) if match else None


def _clip_quote(text: str, limit: int = 240) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _relevant_excerpt(text: str, pattern: re.Pattern[str]) -> str:
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    matched: list[str] = []
    for index, line in enumerate(lines):
        if pattern.search(line):
            matched.append(line)
            if index + 1 < len(lines) and lines[index + 1].startswith("#"):
                matched.append(lines[index + 1])
            break
    if matched:
        return _clip_quote(" ".join(matched))
    if pattern.search(text):
        return _clip_quote(text)
    return ""


def _decision_quote(tree: TreeOfIntent, pattern: re.Pattern[str]) -> str | None:
    for node in tree.root.walk():
        for decision in node.decisions:
            if pattern.search(decision.text):
                return decision.text
    return None
