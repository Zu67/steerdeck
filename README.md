# steerdeck

Live **tree of intent** observability and **non-blocking executive steering with pushback** for coding agents.

When a senior engineer runs Claude Code (and, soon, Cursor or Codex) with nested subagents, raw transcripts and tool-call logs are too noisy to read. steerdeck distills the live run into a tree you can scan in about ten seconds, lets you drop an executive directive **without pausing the worker**, and has a sidecar reviewer **accept or push back with evidence** from the run and the codebase before anything is injected.

This is a local developer tool. It is not a hosted service.

## 60-second quickstart

No API keys. No active agent session.

```bash
git clone https://github.com/Zu67/steerdeck.git
cd steerdeck
uv sync --extra dev
uv run steerdeck demo
```

Once the package is on PyPI, the same demo is:

```bash
uvx steerdeck demo
```

The demo replays a root agent plus two nested subagents refactoring a nightly ingest pipeline. Watch the tree update as the error-handling subagent drifts into a silent fallback. Then:

1. Target **Harden ingest error handling** and submit `don't add a fallback here` — the sidecar **accepts**, citing the drift.
2. Target **Normalize ingest schema** and submit `use SQLite instead of DuckDB` — the sidecar **pushes back** with the DuckDB decision and `src/normalize.py`.
3. Confirm, revise, or withdraw. Confirming writes a settled directive to the inbox. The worker is never paused.

Headless smoke of the same loop:

```bash
uv run steerdeck demo --headless
```

## Watch a real Claude Code session

```bash
uv run steerdeck sessions
uv run steerdeck serve ~/.claude/projects/<project>/<session-id>.jsonl
uv run steerdeck tree ~/.claude/projects/<project>/<session-id>.jsonl
```

`serve` opens a local dashboard on `http://127.0.0.1:8765/`. The adapter reads the append-only session JSONL and nested `subagents/agent-*.jsonl` files, including a partial last line while the session is live.

## Non-blocking steering

Steering never talks to the agent process. After you settle a directive, steerdeck writes:

```text
<workspace>/.steerdeck/inbox/<session-id>/<directive-id>.json
```

Install the Claude Code hook so an active session picks the instruction up at the next safe point (`PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`, `SubagentStart`):

```bash
steerdeck hook print-config
```

Merge that snippet into `.claude/settings.json`. The hook prints `additionalContext` and otherwise stays silent, so it does not block tool use.

CLI path for the same loop:

```bash
steerdeck steer path/to/session.jsonl --target errors --text "don't add a fallback here"
steerdeck inbox
```

## Sidecar backends

| Mode | How |
| --- | --- |
| `mock` (default) | Deterministic local reviewer. Tests and the demo need zero credentials. |
| `anthropic` | `STEERDECK_SIDECAR=anthropic` and `ANTHROPIC_API_KEY` |
| `openai` | `STEERDECK_SIDECAR=openai` and `OPENAI_API_KEY` |

The sidecar returns `accept` or `pushback`. Pushback includes a concrete argument, evidence quotes, and an optional suggested revision. You confirm, revise, or withdraw.

## Architecture

```mermaid
flowchart LR
  logs["Claude Code JSONL\nroot + nested subagents"] --> adapter["Session adapter"]
  adapter --> bundle["Normalized SessionBundle"]
  bundle --> distill["Intent distiller"]
  distill --> tree["Tree of Intent"]
  tree --> ui["Local dashboard / CLI"]
  ui --> directive["Executive directive"]
  directive --> sidecar["Sidecar reviewer\nmock / Anthropic / OpenAI"]
  sidecar -->|accept or pushback| ui
  ui -->|confirm| inbox[".steerdeck/inbox"]
  inbox --> hook["Claude Code hook"]
  hook --> worker["Running agent\nnext safe point"]
```

**Adapters.** `SessionAdapter` is the plug-in point. The Claude Code adapter is real today. A Cursor or Codex adapter only needs to `discover`, `resolve`, `load`, and `fingerprint`, emitting the same `SessionBundle` of normalized events.

**Tree of Intent.** Each node (root + nested subagents) carries current goal, active assumptions, why-trail decisions, files touched, live status, and drift alerts.

**Steering.** Directives are targeted at the root or a specific subagent. Review is advisory until you settle. Delivery is a file inbox plus a hook, so the worker keeps running.

## How this differs from Langfuse, Phoenix, and usage monitors

| | Langfuse / Phoenix | Usage monitors | steerdeck |
| --- | --- | --- | --- |
| Primary question | What did the model call, how long, how much did it cost, how did it score? | How many tokens / dollars did we burn? | What is each agent trying to do, and why? |
| Unit of view | Trace / span | Request or org usage | Agent node in a live tree |
| Nested subagents | Usually flattened into spans | Rarely visible | First-class tree, including nested spawns |
| During the run | Often after-the-fact or trace-follow | Counters | Live distillation + drift alerts |
| Changing course | Out of scope | Out of scope | Non-blocking directive + sidecar pushback |
| Deployment | Often a hosted or collector service | Hosted billing UI | Local CLI + local dashboard only |

Langfuse and Phoenix are the right tools for traces, evals, and latency. Usage monitors are the right tools for spend. steerdeck sits beside them: it is for the engineer who needs to understand a live agent tree and steer it without flying blind or hitting pause.

## Writing an adapter

```python
from pathlib import Path
from steerdeck.adapters.base import SessionAdapter
from steerdeck.adapters.registry import register_adapter

class CursorAdapter(SessionAdapter):
    name = "cursor"
    def discover(self, root: Path | None = None): ...
    def resolve(self, target: Path): ...
    def load(self, ref): ...
    def fingerprint(self, ref) -> str: ...

register_adapter(CursorAdapter())
```

Emit `AgentTranscript` records with `NormalizedEvent` kinds: `prompt`, `text`, `thinking`, `tool_call`, `tool_result`, `spawn`. The distiller, dashboard, and sidecar stay vendor-agnostic.

## Development

```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest
```

## License

Apache-2.0
