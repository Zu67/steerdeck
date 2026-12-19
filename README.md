# steerdeck

Live **tree of intent** observability and **non-blocking executive steering with pushback** for coding agents.

When a senior engineer runs Claude Code (or a Cursor / generic JSONL transcript) with nested subagents, raw tool logs are too noisy to read. steerdeck distills the live run into a tree you can scan in about ten seconds, lets you drop an executive directive **without pausing the worker**, and has a sidecar reviewer **accept, push back, or ask for clarification** with evidence grounded in the actual working tree.

The default sidecar is a **real LLM**. It reads live `git diff` / `git status`, numbered snippets of files the agent touched, and recent pytest/ruff/shell output from the session log. It must return structured JSON with `file:line` citations. There is no silent fallback to canned regexes.

This is a local developer tool. It is not a hosted service.

![Live session: sidecar pushback citing src/ingest.py:42 from git diff](https://raw.githubusercontent.com/Zu67/steerdeck/main/docs/demo.svg)

The visual above is a **real-usage** session (Anthropic sidecar, live git diff, file:line citation). The offline regex loop lives under **Offline demo mode** below and is labeled as such in the CLI and dashboard.

## Install

```bash
pip install steerdeck
```

Zero-key demo without cloning:

```bash
uvx steerdeck demo
```

From a source checkout (development):

```bash
git clone https://github.com/Zu67/steerdeck.git
cd steerdeck
uv sync --extra dev
```

## Real usage

Attach to a live Claude Code session on a real repo. Export an API key first — steerdeck will not pretend to review without one.

```bash
git clone https://github.com/Zu67/steerdeck.git
cd steerdeck
uv sync --extra dev

export ANTHROPIC_API_KEY=sk-ant-...          # or OPENAI_API_KEY
# optional:
export STEERDECK_MODEL=claude-sonnet-4-5     # any Anthropic / OpenAI-compatible model
# export OPENAI_BASE_URL=https://openrouter.ai/api/v1
# export OPENAI_BASE_URL=http://127.0.0.1:11434/v1   # Ollama, vLLM, etc.

uv run steerdeck sessions
uv run steerdeck serve ~/.claude/projects/<project>/<session-id>.jsonl
```

If neither `ANTHROPIC_API_KEY` nor `OPENAI_API_KEY` is set, `serve` / `steer` / `supervise` fail immediately with setup instructions. They never fall back to the demo regex reviewer.

Provider selection:

| Source | When it is used |
| --- | --- |
| `ANTHROPIC_API_KEY` | Default if set. Model from `STEERDECK_MODEL` (or `STEERDECK_ANTHROPIC_MODEL`). |
| `OPENAI_API_KEY` | Used when Anthropic is unset. `OPENAI_BASE_URL` makes OpenRouter / Ollama / vLLM work. |
| `--sidecar anthropic\|openai` | Force a provider. |
| `--sidecar mock` / `--reviewer mock` / `--mock` / `--demo` | Offline regex reviewer. **Explicit only.** |

The adapter tails the append-only session JSONL **and** nested `subagents/agent-*.jsonl` files that appear mid-run, including a partial last line, malformed lines, huge tool dumps, `parentUuid` / `sessionId` / `isSidechain` correlation, and `Edit` / `Write` / `Bash` / `Task` / `Agent` / `Read` / `Grep` blocks.

What the sidecar actually sees before it votes:

- `git status --short`
- unstaged + staged `git diff` (truncated on a line boundary)
- numbered snippets of files the agent touched or that the directive names
- recent command output from the session (failing `pytest`, `ruff`, `Bash`)

Return schema (strict, retried once, then a hard error):

```json
{
  "verdict": "accept" | "pushback" | "clarify",
  "rationale": "…",
  "citations": [{"file": "src/ingest.py", "line": 42, "excerpt": "return []"}],
  "suggested_directive": "don't add a fallback here; fail the load"
}
```

## Offline demo mode (`--demo`)

Zero API keys. A canned regex sidecar that only knows the fixture's sqlite / DuckDB / auth / fallback story. Useful for a 10-second evaluation and for CI. It is **not** the production path.

```bash
uvx steerdeck demo
uv run steerdeck demo
uv run steerdeck demo --headless
uv run steerdeck supervise --demo --once --json
```

The CLI prints `OFFLINE DEMO MODE` and the dashboard shows an `offline demo` pill. JSON from `supervise --demo --once --json` includes `"mode": "offline-demo"`.

The demo replays a root agent plus two nested subagents. Watch the error-handling subagent drift into a silent fallback, then:

1. Target **Harden ingest error handling** → `don't add a fallback here` → mock sidecar **accepts**.
2. Target **Normalize ingest schema** → `use SQLite instead of DuckDB` → mock sidecar **pushes back**.
3. Confirm writes `.steerdeck/inbox`. The worker is never paused.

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

```bash
steerdeck steer path/to/session.jsonl --target errors --text "don't add a fallback here"
steerdeck review --id <directive-id> --action confirm
steerdeck inbox
```

## Agent-driven monitoring and steering

### JSON CLI

```bash
steerdeck inspect path/to/session.jsonl --json
steerdeck steer --session path/to/session.jsonl --target errors --directive "don't add a fallback here" --json
steerdeck review --session path/to/session.jsonl --id <directive-id> --action confirm --json
```

`inspect` is read-only and does not require an API key. `steer` still runs the sidecar.

### MCP server

```bash
steerdeck mcp --session path/to/session.jsonl
```

| Tool | Purpose |
| --- | --- |
| `get_intent_tree` | Live Tree of Intent |
| `list_drift_alerts` | Drift and warning alerts |
| `propose_steering` | Submit a directive for sidecar review |
| `resolve_steering` | `confirm`, `revise`, or `withdraw` |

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
  - id: leave-auth
    description: do not modify auth/
    match:
      files_contain: [auth/]
    directive: leave auth/ untouched
    human_only: true
```

- Sidecar `accept` and the rule allows auto-steer → settle and write `.steerdeck/inbox`
- Sidecar `pushback` / `clarify`, or the rule is `human_only` → log the debate and leave it for the engineer. `human_only` never auto-steers, even on accept.

```bash
steerdeck supervise path/to/session.jsonl --policy steerdeck.yaml
```

## Architecture

```mermaid
flowchart LR
  logs["Claude Code / Cursor / generic JSONL"] --> adapter["Session adapter"]
  adapter --> bundle["Normalized SessionBundle"]
  bundle --> distill["Intent distiller"]
  distill --> tree["Tree of Intent"]
  git["git diff + status + numbered files"] --> evidence["Workspace evidence"]
  tree --> evidence
  evidence --> sidecar["Sidecar LLM"]
  tree --> ui["Dashboard / JSON CLI / MCP"]
  tree --> supervisor["Supervisor / steerdeck.yaml"]
  ui --> directive["Executive directive"]
  supervisor --> directive
  directive --> sidecar
  sidecar -->|accept / pushback / clarify| ui
  sidecar -->|auto-steer or escalate| supervisor
  ui -->|confirm| inbox[".steerdeck/inbox"]
  inbox --> hook["Claude Code hook"]
  hook --> worker["Running agent, next safe point"]
```

**Adapters.** `claude-code` is the production parser. `generic` and `cursor` accept OpenAI-style chat JSONL and hook-event JSONL; see [`tests/test_generic_adapter.py`](https://github.com/Zu67/steerdeck/blob/main/tests/test_generic_adapter.py) for the shapes that are natively tested.

**Sidecar.** Production path: Anthropic Messages or OpenAI-compatible Chat Completions, with schema validation and one retry. Mock regexes live in `steerdeck.mock_sidecar` and are constructed only when mock/demo is explicit.

## How this differs from Langfuse, Phoenix, and usage monitors

| | Langfuse / Phoenix | Usage monitors | steerdeck |
| --- | --- | --- | --- |
| Primary question | What did the model call, how long, how much did it cost? | How many tokens / dollars? | What is each agent trying to do, and why? |
| Unit of view | Trace / span | Request or org usage | Agent node in a live tree |
| Nested subagents | Usually flattened | Rarely visible | First-class tree |
| Changing course | Out of scope | Out of scope | Non-blocking directive + grounded pushback |
| Deployment | Often hosted | Hosted billing UI | Local CLI + local dashboard |

## Writing an adapter

```python
from pathlib import Path
from steerdeck.adapters.base import SessionAdapter
from steerdeck.adapters.registry import register_adapter

class CodexAdapter(SessionAdapter):
    name = "codex"
    def discover(self, root: Path | None = None): ...
    def resolve(self, target: Path): ...
    def load(self, ref): ...
    def fingerprint(self, ref) -> str: ...

register_adapter(CodexAdapter())
```

Emit `AgentTranscript` records with `NormalizedEvent` kinds: `prompt`, `text`, `thinking`, `tool_call`, `tool_result`, `spawn`.

Natively tested transcript shapes:

1. **Claude Code JSONL** — `type: user|assistant`, `tool_use` / `tool_result`, nested `subagents/agent-*.jsonl`, `parentUuid` / `sessionId` / `isSidechain`.
2. **OpenAI-style chat JSONL** — `role` + `tool_calls` (`generic` / `cursor` adapters).
3. **Hook-event JSONL** — `hook_event_name` + `tool_name` / `tool_input` (`cursor` adapter).

## Development

```bash
uv sync --extra dev
uv run ruff check src tests
uv run ruff format --check src tests
uv run pytest
uv run steerdeck supervise --demo --once --json
```

CI runs the same checks on Python 3.11, 3.12, and 3.13.

## License

Apache-2.0
