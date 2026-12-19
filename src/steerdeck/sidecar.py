"""Production sidecar reviewer: a real LLM grounded in workspace evidence.

The canned regex reviewer lives in `steerdeck.mock_sidecar` and is constructed
only when `--demo`, `--mock`, `--sidecar mock`, or `STEERDECK_SIDECAR=mock` is
set. The default path never falls back to it.
"""

from __future__ import annotations

import json
from typing import Protocol

from steerdeck.llm import (
    REVIEW_JSON_SCHEMA,
    SETUP_MESSAGE,
    VALID_VERDICTS,
    SidecarResponseError,
    SidecarSetupError,
    complete_json,
    require_api_key,
    resolve_llm_provider,
)
from steerdeck.models import Citation, Evidence, IntentNode, ReviewResult, TreeOfIntent
from steerdeck.workspace import WorkspaceEvidence, collect_evidence, ground_citations
from steerdeck.workspace import gather_files as gather_files


class Sidecar(Protocol):
    name: str

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
        evidence: WorkspaceEvidence | None = None,
    ) -> ReviewResult: ...


def default_backend() -> str:
    return resolve_llm_provider(None)


def build_sidecar(backend: str | None = None) -> Sidecar:
    name = resolve_llm_provider(backend)
    if name == "mock":
        from steerdeck.mock_sidecar import MockSidecar

        return MockSidecar()
    if name == "anthropic":
        require_api_key("anthropic")
        return AnthropicSidecar()
    if name == "openai":
        require_api_key("openai")
        return OpenAISidecar()
    raise SidecarSetupError(SETUP_MESSAGE)


class AnthropicSidecar:
    name = "anthropic"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
        evidence: WorkspaceEvidence | None = None,
    ) -> ReviewResult:
        return _llm_review(self.name, directive, target, tree, files, evidence)


class OpenAISidecar:
    name = "openai"

    def review(
        self,
        directive: str,
        target: IntentNode,
        tree: TreeOfIntent,
        files: dict[str, str],
        evidence: WorkspaceEvidence | None = None,
    ) -> ReviewResult:
        return _llm_review(self.name, directive, target, tree, files, evidence)


def _llm_review(
    backend: str,
    directive: str,
    target: IntentNode,
    tree: TreeOfIntent,
    files: dict[str, str],
    evidence: WorkspaceEvidence | None,
) -> ReviewResult:
    packed = evidence or collect_evidence(tree, target, directive)
    if not packed.files and files:
        packed.files = files
    prompt = _review_prompt(directive, target, tree, packed)
    system = (
        "You are a sidecar reviewer for coding-agent steering. "
        "You see the live tree of intent and grounded workspace evidence. " + REVIEW_JSON_SCHEMA
    )
    payload = complete_json(
        backend,
        prompt,
        system=system,
        retries=1,
        validate=lambda item: parse_review_payload(item, backend) is not None,
    )
    result = parse_review_payload(payload, backend=backend)
    if result is None:
        raise SidecarResponseError(
            "Sidecar JSON did not match the required review schema "
            "(verdict, rationale, citations[], suggested_directive)."
        )
    result.citations = ground_citations(result.citations, packed)
    return result


def _review_prompt(
    directive: str,
    target: IntentNode,
    tree: TreeOfIntent,
    evidence: WorkspaceEvidence,
) -> str:
    summary = {
        "directive": directive,
        "target": {
            "id": target.id,
            "name": target.name,
            "goal": target.goal,
            "assumptions": target.assumptions,
            "decisions": [item.text for item in target.decisions],
            "files": [item.path for item in target.files_touched],
            "alerts": [item.text for item in target.alerts],
            "status": target.status,
            "activity": target.current_activity,
        },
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
        "workspace_evidence": evidence.to_prompt_dict(),
    }
    return (
        "Evaluate this executive directive against the live coding-agent run.\n"
        "Use git diff, numbered snippets, and command output as the source of truth.\n"
        + REVIEW_JSON_SCHEMA
        + "\n"
        + json.dumps(summary, indent=2)
    )


def parse_review_payload(payload: dict, backend: str) -> ReviewResult | None:
    if not isinstance(payload, dict):
        return None
    verdict = payload.get("verdict")
    if verdict not in VALID_VERDICTS:
        return None
    rationale = payload.get("rationale") or payload.get("argument")
    if not isinstance(rationale, str) or not rationale.strip():
        return None
    raw_citations = payload.get("citations")
    if raw_citations is None:
        raw_citations = payload.get("evidence") or []
    if not isinstance(raw_citations, list):
        return None
    citations: list[Citation] = []
    evidence_items: list[Evidence] = []
    for item in raw_citations:
        if not isinstance(item, dict):
            continue
        path = str(item.get("file") or item.get("ref") or "")
        excerpt = str(item.get("excerpt") or item.get("quote") or "")
        line_raw = item.get("line")
        line: int | None
        try:
            line = int(line_raw) if line_raw is not None and str(line_raw).strip() != "" else None
        except (TypeError, ValueError):
            line = None
        citations.append(Citation(file=path, line=line, excerpt=excerpt))
        evidence_items.append(
            Evidence(
                kind=str(item.get("kind") or "file"),
                ref=f"{path}:{line}" if path and line is not None else path,
                quote=excerpt,
            )
        )
    suggested = payload.get("suggested_directive")
    if suggested is None:
        suggested = payload.get("suggested_revision")
    suggested_text = str(suggested) if suggested else None
    return ReviewResult(
        verdict=verdict,
        argument=rationale.strip(),
        evidence=evidence_items,
        citations=citations,
        suggested_revision=suggested_text,
        suggested_directive=suggested_text,
        backend=backend,
    )


def __getattr__(name: str):
    # Tests and older imports may still ask for MockSidecar from this module.
    if name == "MockSidecar":
        from steerdeck.mock_sidecar import MockSidecar

        return MockSidecar
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
