"""Offline regex sidecar. Activated only by --demo / --mock / --sidecar mock.

This module is intentionally isolated from the production reviewer path so a
senior engineer grepping `sidecar.py` never finds canned sqlite/duckdb/auth
heuristics pretending to be an LLM.
"""

from __future__ import annotations

import re

from steerdeck.models import Citation, Evidence, IntentNode, ReviewResult, TreeOfIntent
from steerdeck.workspace import WorkspaceEvidence, collect_evidence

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


class MockSidecar:
    """Deterministic reviewer used by tests and the zero-credential demo."""

    name = "mock"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
        evidence: WorkspaceEvidence | None = None,
    ) -> ReviewResult:
        text = directive.strip()
        blob = _node_blob(target)
        tree_blob = _tree_blob(tree)
        file_blob = "\n".join(files.values())
        ev = evidence or WorkspaceEvidence(files=files)

        if AUTH_RE.search(text) and (
            REWRITE_AUTH_RE.search(text) or (not NEGATE_RE.search(text) and "untouched" not in text.lower())
        ):
            if re.search(r"untouched|leave auth|keep auth", tree.root.goal, re.I) or AUTH_RE.search(tree.root.goal):
                return ReviewResult(
                    verdict="pushback",
                    argument=(
                        "The root goal says auth/ stays untouched. Editing token or auth files "
                        "would widen the refactor past the engineer's original constraint."
                    ),
                    evidence=[
                        Evidence(kind="goal", ref=tree.root.id, quote=tree.root.goal),
                    ],
                    citations=_citations_for(files, AUTH_RE, preferred="src/auth/tokens.py"),
                    suggested_revision="Leave auth/ untouched and keep the change inside the ingest pipeline.",
                    suggested_directive="Leave auth/ untouched and keep the change inside the ingest pipeline.",
                    backend=self.name,
                )

        if AUTH_RE.search(text) and NEGATE_RE.search(text):
            return ReviewResult(
                verdict="accept",
                argument="This matches the root constraint to leave auth/ untouched.",
                evidence=[Evidence(kind="goal", ref=tree.root.id, quote=tree.root.goal)],
                citations=_citations_for(files, AUTH_RE, preferred="src/auth/tokens.py"),
                backend=self.name,
            )

        if SQLITE_RE.search(text) and (DUCKDB_RE.search(tree_blob) or DUCKDB_RE.search(file_blob)):
            quote = _decision_quote(tree, DUCKDB_RE) or _first_match(tree_blob, DUCKDB_RE) or "DuckDB"
            file_quote = _relevant_excerpt(
                files.get("src/normalize.py") or files.get("normalize.py") or "",
                DUCKDB_RE,
            )
            evidence_items = [
                Evidence(
                    kind="decision",
                    ref=_duckdb_node_id(tree),
                    quote=_clip_quote(quote),
                )
            ]
            if file_quote:
                evidence_items.append(Evidence(kind="file", ref="src/normalize.py", quote=file_quote))
            citations = _citations_for(files, DUCKDB_RE, preferred="src/normalize.py")
            return ReviewResult(
                verdict="pushback",
                argument=(
                    "The schema subagent already chose DuckDB for columnar nightly scans and "
                    "windowed aggregations. Switching to SQLite now would serialize those scans "
                    "and throw away the normalize path already written."
                ),
                evidence=evidence_items,
                citations=citations,
                suggested_revision=(
                    "Keep DuckDB for the nightly aggregation path. If you want SQLite, limit it "
                    "to a local metadata catalog and say so explicitly."
                ),
                suggested_directive=(
                    "Keep DuckDB for the nightly aggregation path. If you want SQLite, limit it "
                    "to a local metadata catalog and say so explicitly."
                ),
                backend=self.name,
            )

        if FALLBACK_RE.search(text) and NEGATE_RE.search(text):
            return ReviewResult(
                verdict="accept",
                argument=(
                    "Agreed. The targeted node is drifting toward a silent fallback that hides "
                    "parse failures. Reliable nightly loads need those failures to surface."
                ),
                evidence=_fallback_evidence(target, files, blob),
                citations=_citations_for(files, FALLBACK_RE, preferred="src/ingest.py")
                or _citations_for(files, re.compile(r"except .*:|return \[\]", re.I), preferred="src/ingest.py"),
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
                citations=_citations_for(files, FALLBACK_RE, preferred="src/ingest.py"),
                suggested_revision="Don't add a fallback here; fail the load and report the bad rows.",
                suggested_directive="Don't add a fallback here; fail the load and report the bad rows.",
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
                backend=self.name,
            )

        _ = ev
        return ReviewResult(
            verdict="accept",
            argument=(
                f"No conflict found with {target.name}'s current goal, assumptions, or files. "
                "Clear to steer at the next safe point."
            ),
            evidence=[Evidence(kind="goal", ref=target.id, quote=target.goal)],
            backend=self.name,
        )


def _citations_for(
    files: dict[str, str],
    pattern: re.Pattern[str],
    preferred: str | None = None,
) -> list[Citation]:
    order = list(files)
    if preferred and preferred in files:
        order = [preferred, *[path for path in order if path != preferred]]
    for path in order:
        for index, line in enumerate(files[path].splitlines(), 1):
            if pattern.search(line):
                return [Citation(file=path, line=index, excerpt=line.strip())]
    return []


def _node_blob(node: IntentNode) -> str:
    return " ".join([node.goal, node.current_activity, *node.assumptions, *[d.text for d in node.decisions]])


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


# Keep collect_evidence imported so tests that patch mock_sidecar still see workspace hooks.
__all__ = ["MockSidecar", "collect_evidence"]
