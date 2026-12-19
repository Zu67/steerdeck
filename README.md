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

## Agent-driven monitoring and steering

An AI agent can watch the same Tree of Intent a human sees, without scraping the dashboard.

### JSON CLI

```bash
steerdeck inspect path/to/session.jsonl --json
steerdeck steer --session path/to/session.jsonl --target errors --directive "don't add a fallback here" --json
steerdeck review --session path/to/session.jsonl --id <directive-id> --action confirm --json
steerdeck review --session path/to/session.jsonl --id <directive-id> --action revise --text "..." --json
steerdeck review --session path/to/session.jsonl --id <directive-id> --action withdraw --json
```

`inspect` returns the tree, drift alerts, open directives, inbox, and supervisor debates. `steer` still runs the sidecar. `review` is the confirm / revise / withdraw step.

### MCP server

```bash
steerdeck mcp --session path/to/session.jsonl
```

The stdio server speaks MCP and exposes:

| Tool | Purpose |
| --- | --- |
| `get_intent_tree` | Live Tree of Intent |
| `list_drift_alerts` | Drift and warning alerts |
| `propose_steering` | Submit a directive for sidecar review |
| `resolve_steering` | `confirm`, `revise`, or `withdraw` |

Point an MCP client at `steerdeck mcp`. Pass `session` on each tool call, or start the server with `--session`.

### Supervisor mode

`steerdeck supervise` reads a declarative taste policy and watches the live tree. When a node drifts, the supervisor drafts a directive and runs it through the **same sidecar** a human uses.

```yaml
# steerdeck.yaml
version: 1
escalation:
  auto_steer_on_accept: true
  escalate_on_pushback: true
rules:
  - id: no-silent-fallback
    description: never add silent fallbacks
    match:
      any_text: [fallback, empty DataFrame]
    directive: don't add a fallback here; fail the load and report the bad rows
    on_accept: auto_steer
    on_pushback: escalate
  - id: keep-duckdb
    description: keep DuckDB
    match:
      any_text: [SQLite]
    directive: keep DuckDB for the nightly aggregation path
  - id: leave-auth
    description: do not modify auth/
    match:
      files_contain: [auth/]
    directive: leave auth/ untouched
    human_only: true
```

Escalation:

- Sidecar `accept` and the rule allows auto-steer → settle and write `.steerdeck/inbox`
- Sidecar `pushback`, or the rule is `human_only` / `escalate_on_pushback` → log the supervisor-vs-sidecar debate and surface it in the dashboard and CLI for the engineer

Zero-credential demo:

```bash
uv run steerdeck supervise --demo
uv run steerdeck supervise --demo --once --json
```

`--demo` plants the fallback drift plus a SQLite consideration and an `auth/` read, then runs the policy above. Mock mode needs no API keys. Set `STEERDECK_SUPERVISOR=anthropic` or `openai` (with the matching API key) to let a model draft the directive text; the sidecar loop stays the same.

```bash
steerdeck supervise path/to/session.jsonl --policy steerdeck.yaml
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
  tree --> ui["Local dashboard / JSON CLI / MCP"]
  tree --> supervisor["Supervisor\nsteerdeck.yaml"]
  ui --> directive["Executive directive"]
  supervisor --> directive
  directive --> sidecar["Sidecar reviewer\nmock / Anthropic / OpenAI"]
  sidecar -->|accept or pushback| ui
  sidecar -->|auto-steer or escalate| supervisor
  ui -->|confirm| inbox[".steerdeck/inbox"]
  supervisor -->|auto-steer| inbox
  inbox --> hook["Claude Code hook"]
  hook --> worker["Running agent\nnext safe point"]
```

**Adapters.** `SessionAdapter` is the plug-in point. The Claude Code adapter is real today. A Cursor or Codex adapter only needs to `discover`, `resolve`, `load`, and `fingerprint`, emitting the same `SessionBundle` of normalized events.

**Tree of Intent.** Each node (root + nested subagents) carries current goal, active assumptions, why-trail decisions, files touched, live status, and drift alerts.

**Steering.** Directives are targeted at the root or a specific subagent. Review is advisory until you settle. Delivery is a file inbox plus a hook, so the worker keeps running.

**Supervisor.** A policy file turns taste rules into drafted directives. Auto-steer happens only after the sidecar accepts and the rule allows it. Pushback and `human_only` rules stay with the engineer.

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
