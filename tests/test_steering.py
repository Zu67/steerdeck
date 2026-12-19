from __future__ import annotations

import json
from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.hooks import run_claude_hook
from steerdeck.intent import distill
from steerdeck.sidecar import MockSidecar
from steerdeck.steering import SteeringStore


def test_confirm_writes_inbox_and_hook_delivers(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    tree = distill(adapter.load(ref))
    state = demo_session["workspace"] / ".steerdeck"
    store = SteeringStore(state, ref.session_id, MockSidecar())
    directive = store.submit(tree, "errors", "don't add a fallback here")
    assert directive.status == "accepted"
    settled = store.confirm(directive.id)
    assert settled.status == "settled"
    inbox_file = state / "inbox" / ref.session_id / f"{directive.id}.json"
    assert inbox_file.exists()
    payload = json.loads(inbox_file.read_text(encoding="utf-8"))
    assert payload["instruction"] == "don't add a fallback here"

    hook_out = run_claude_hook(
        json.dumps(
            {
                "session_id": ref.session_id,
                "cwd": str(demo_session["workspace"]),
                "hook_event_name": "PreToolUse",
                "agent_id": "errors",
            }
        ),
        state_dir=state,
    )
    data = json.loads(hook_out)
    context = data["hookSpecificOutput"]["additionalContext"]
    assert "don't add a fallback here" in context
    # Delivered once.
    again = run_claude_hook(
        json.dumps(
            {
                "session_id": ref.session_id,
                "cwd": str(demo_session["workspace"]),
                "hook_event_name": "PreToolUse",
                "agent_id": "errors",
            }
        ),
        state_dir=state,
    )
    assert again == ""


def test_revise_reruns_sidecar(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    tree = distill(adapter.load(ref))
    store = SteeringStore(demo_session["workspace"] / ".steerdeck", ref.session_id, MockSidecar())
    original = store.submit(tree, "schema", "use SQLite instead of DuckDB")
    revised = store.revise(tree, original.id, "keep DuckDB for the nightly aggregation path")
    assert store.get(original.id).status == "withdrawn"
    assert revised.revision_of == original.id
    assert revised.review is not None
    assert revised.review.verdict == "accept"


def test_pushback_can_be_withdrawn(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    tree = distill(adapter.load(ref))
    store = SteeringStore(demo_session["workspace"] / ".steerdeck", ref.session_id, MockSidecar())
    directive = store.submit(tree, "schema", "use SQLite instead of DuckDB")
    assert directive.status == "pushback"
    withdrawn = store.withdraw(directive.id)
    assert withdrawn.status == "withdrawn"
    inbox = demo_session["workspace"] / ".steerdeck" / "inbox" / ref.session_id
    assert list(inbox.glob("*.json")) == []
