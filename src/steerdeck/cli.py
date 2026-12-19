"""steerdeck command-line interface."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path

from steerdeck import __version__ as _fallback_version
from steerdeck.adapters import get_adapter, list_adapters
from steerdeck.control import SessionControl
from steerdeck.demo import (
    complete_fixture,
    materialize_demo,
    plant_supervisor_signals,
    start_replay_thread,
)
from steerdeck.hooks import hook_config_snippet, run_claude_hook
from steerdeck.intent import distill
from steerdeck.llm import SidecarResponseError, SidecarSetupError
from steerdeck.mcp_server import McpServer
from steerdeck.policy import find_policy, load_policy
from steerdeck.server import DeckApp, serve, wait_forever
from steerdeck.sidecar import build_sidecar
from steerdeck.steering import SteeringStore, default_state_dir
from steerdeck.supervisor import Supervisor, SupervisorLog


def _package_version() -> str:
    try:
        return pkg_version("steerdeck")
    except PackageNotFoundError:
        return _fallback_version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="steerdeck",
        description="Live tree-of-intent observability and non-blocking steering for coding agents.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_package_version()}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="60-second zero-credential demo")
    demo.add_argument("--host", default="127.0.0.1")
    demo.add_argument("--port", type=int, default=8765)
    demo.add_argument("--no-browser", action="store_true")
    demo.add_argument("--no-replay", action="store_true", help="Load the completed fixture immediately")
    demo.add_argument("--headless", action="store_true", help="Run the demo loop without a server")
    demo.add_argument("--dir", type=Path, default=None, help="Demo working directory")

    serve_p = sub.add_parser("serve", help="Watch a live session in the local dashboard")
    serve_p.add_argument("session", nargs="?", help="Transcript path, session dir, or Claude projects root")
    serve_p.add_argument("--adapter", default="claude-code", choices=list_adapters() or ["claude-code"])
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8765)
    serve_p.add_argument("--no-browser", action="store_true")
    _add_reviewer_flags(serve_p)

    tree_p = sub.add_parser("tree", help="Print the current tree of intent")
    tree_p.add_argument("session", nargs="?", help="Transcript path or session directory")
    tree_p.add_argument("--adapter", default="claude-code")
    tree_p.add_argument("--json", action="store_true")

    inspect_p = sub.add_parser("inspect", help="Machine-readable tree, alerts, and steering state")
    inspect_p.add_argument("session", nargs="?", help="Transcript path or session directory")
    inspect_p.add_argument("--session", dest="session_flag", default=None)
    inspect_p.add_argument("--adapter", default="claude-code")
    _add_reviewer_flags(inspect_p)
    inspect_p.add_argument("--json", action="store_true", default=True)

    sessions_p = sub.add_parser("sessions", help="List discoverable sessions")
    sessions_p.add_argument("--adapter", default="claude-code")
    sessions_p.add_argument("--root", type=Path, default=None)

    steer_p = sub.add_parser("steer", help="Submit a directive for sidecar review")
    steer_p.add_argument("session", nargs="?")
    steer_p.add_argument("--session", dest="session_flag", default=None)
    steer_p.add_argument("--target", default="root")
    steer_p.add_argument("--text", default=None)
    steer_p.add_argument("--directive", default=None)
    steer_p.add_argument("--adapter", default="claude-code")
    _add_reviewer_flags(steer_p)
    steer_p.add_argument("--confirm", action="store_true", help="Settle immediately if accepted")
    steer_p.add_argument("--json", action="store_true")

    review_p = sub.add_parser("review", help="Confirm, revise, or withdraw a reviewed directive")
    review_p.add_argument("session", nargs="?")
    review_p.add_argument("--session", dest="session_flag", default=None)
    review_p.add_argument("--id", required=True)
    review_p.add_argument("--action", required=True, choices=["confirm", "revise", "withdraw"])
    review_p.add_argument("--text", default=None)
    review_p.add_argument("--adapter", default="claude-code")
    _add_reviewer_flags(review_p)
    review_p.add_argument("--json", action="store_true")

    supervise_p = sub.add_parser("supervise", help="Watch the tree and auto-steer against a taste policy")
    supervise_p.add_argument("session", nargs="?")
    supervise_p.add_argument("--session", dest="session_flag", default=None)
    supervise_p.add_argument("--policy", type=Path, default=None)
    supervise_p.add_argument("--demo", action="store_true")
    supervise_p.add_argument("--once", action="store_true", help="Run one supervisor pass and exit")
    supervise_p.add_argument("--dir", type=Path, default=None)
    supervise_p.add_argument("--adapter", default="claude-code")
    _add_reviewer_flags(supervise_p)
    supervise_p.add_argument("--host", default="127.0.0.1")
    supervise_p.add_argument("--port", type=int, default=8765)
    supervise_p.add_argument("--no-browser", action="store_true")
    supervise_p.add_argument("--json", action="store_true")

    mcp_p = sub.add_parser("mcp", help="Run the stdio MCP server for agent clients")
    mcp_p.add_argument("--session", default=None)
    mcp_p.add_argument("--adapter", default="claude-code")
    _add_reviewer_flags(mcp_p)

    inbox_p = sub.add_parser("inbox", help="Show settled steering directives")
    inbox_p.add_argument("--state-dir", type=Path, default=None)
    inbox_p.add_argument("--session-id", default=None)

    hook_p = sub.add_parser("hook", help="Claude Code hook helper")
    hook_sub = hook_p.add_subparsers(dest="hook_command", required=True)
    hook_sub.add_parser("claude", help="Read a hook event on stdin and emit additionalContext")
    hook_sub.add_parser("print-config", help="Print a Claude Code settings snippet")

    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            return cmd_demo(args)
        if args.command == "serve":
            return cmd_serve(args)
        if args.command == "tree":
            return cmd_tree(args)
        if args.command == "inspect":
            return cmd_inspect(args)
        if args.command == "sessions":
            return cmd_sessions(args)
        if args.command == "steer":
            return cmd_steer(args)
        if args.command == "review":
            return cmd_review(args)
        if args.command == "supervise":
            return cmd_supervise(args)
        if args.command == "mcp":
            return cmd_mcp(args)
        if args.command == "inbox":
            return cmd_inbox(args)
        if args.command == "hook":
            return cmd_hook(args)
    except SidecarSetupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except SidecarResponseError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    parser.error("unknown command")
    return 2


def _add_reviewer_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sidecar",
        default=None,
        help="auto | anthropic | openai | mock. Default: auto-detect from API keys.",
    )
    parser.add_argument("--reviewer", default=None, help="Alias for --sidecar")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Force the offline regex sidecar (same as --sidecar mock / --demo)",
    )


def _sidecar_choice(args: argparse.Namespace) -> str | None:
    if getattr(args, "mock", False):
        return "mock"
    return getattr(args, "reviewer", None) or getattr(args, "sidecar", None)


def cmd_demo(args: argparse.Namespace) -> int:
    dest = args.dir or Path.cwd() / ".steerdeck-demo"
    paths = materialize_demo(dest)
    cwd = str(paths["workspace"].resolve())
    if args.no_replay or args.headless:
        complete_fixture(paths, cwd)
    if args.headless:
        return _headless_demo(paths, cwd)
    adapter = get_adapter("claude-code")
    ref = adapter.resolve(paths["transcript"])
    sidecar = build_sidecar("mock")
    store = SteeringStore(paths["workspace"] / ".steerdeck", ref.session_id, sidecar)
    app = DeckApp(adapter, ref, store, sidecar, demo=True)
    stop_replay = None
    if not args.no_replay:
        _thread, stop_replay = start_replay_thread(paths, cwd)
    httpd = serve(app, args.host, args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"steerdeck demo  {url}", flush=True)
    print("OFFLINE DEMO MODE  (regex sidecar, no API keys — not production)", flush=True)
    print("Try: don't add a fallback here   → target the errors subagent", flush=True)
    print("Try: use SQLite instead of DuckDB → expect pushback", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        wait_forever(httpd)
    finally:
        app.stop()
        if stop_replay:
            stop_replay.set()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    adapter = get_adapter(args.adapter)
    ref = _resolve_session(adapter, args.session)
    sidecar = build_sidecar(_sidecar_choice(args))
    state = default_state_dir(ref.cwd)
    store = SteeringStore(state, ref.session_id, sidecar)
    demo_mode = sidecar.name == "mock"
    app = DeckApp(adapter, ref, store, sidecar, demo=demo_mode)
    httpd = serve(app, args.host, args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"steerdeck  {url}", flush=True)
    print(f"session    {ref.session_id}", flush=True)
    print(f"sidecar    {sidecar.name}", flush=True)
    if demo_mode:
        print("OFFLINE DEMO MODE  mock sidecar — not a production LLM reviewer", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        wait_forever(httpd)
    finally:
        app.stop()
    return 0


def cmd_tree(args: argparse.Namespace) -> int:
    adapter = get_adapter(args.adapter)
    ref = _resolve_session(adapter, args.session)
    tree = distill(adapter.load(ref))
    if args.json:
        print(json.dumps(tree.to_dict(), indent=2))
        return 0
    _print_tree(tree.root, indent=0)
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    adapter = get_adapter(args.adapter)
    refs = adapter.discover(args.root)
    if not refs:
        print("No sessions found.")
        return 0
    for ref in refs:
        print(f"{ref.session_id}\t{ref.path}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    control = SessionControl(_session_arg(args), args.adapter, _sidecar_choice(args))
    snapshot = control.inspect()
    if args.json:
        print(json.dumps(snapshot, indent=2))
        return 0
    _print_tree(control.tree().root, 0)
    for alert in snapshot["alerts"]:
        print(f"! {alert['node_id']}: {alert['text']}")
    return 0


def cmd_steer(args: argparse.Namespace) -> int:
    text = args.directive or args.text
    if not text:
        raise SystemExit("steer requires --directive or --text")
    control = SessionControl(_session_arg(args), args.adapter, _sidecar_choice(args))
    directive = control.steer(args.target, text, source="human")
    print(json.dumps(directive, indent=2))
    if args.confirm and directive.get("status") == "accepted":
        settled = control.review(directive["id"], "confirm")
        print(json.dumps(settled, indent=2))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    control = SessionControl(_session_arg(args), args.adapter, _sidecar_choice(args))
    result = control.review(args.id, args.action, args.text)
    print(json.dumps(result, indent=2))
    return 0


def cmd_supervise(args: argparse.Namespace) -> int:
    if args.demo:
        dest = args.dir or Path.cwd() / ".steerdeck-supervise-demo"
        paths = materialize_demo(dest)
        cwd = str(paths["workspace"].resolve())
        complete_fixture(paths, cwd)
        plant_supervisor_signals(paths, cwd)
        session = paths["transcript"]
        policy_path = args.policy or (paths["workspace"] / "steerdeck.yaml")
        sidecar_name = _sidecar_choice(args) or "mock"
    else:
        session = Path(_session_arg(args)) if _session_arg(args) else None
        policy_path = args.policy
        sidecar_name = _sidecar_choice(args)
        paths = None
        cwd = None
    adapter = get_adapter(args.adapter)
    ref = adapter.resolve(session) if session else _resolve_session(adapter, None)
    cwd = cwd or ref.cwd
    policy_file = find_policy(policy_path, Path(cwd) if cwd else Path.cwd())
    if policy_file is None:
        raise SystemExit("No steerdeck.yaml found. Pass --policy or run from a workspace that has one.")
    policy = load_policy(policy_file)
    sidecar = build_sidecar(sidecar_name)
    store = SteeringStore(default_state_dir(ref.cwd), ref.session_id, sidecar)
    supervisor = Supervisor(
        policy,
        store,
        SupervisorLog(store.state_dir, ref.session_id),
        sidecar,
    )
    tree = distill(adapter.load(ref))
    result = supervisor.run_once(tree)
    if args.demo and not args.json:
        print("OFFLINE DEMO MODE  (regex sidecar, no API keys — not production)", flush=True)
    if args.once or args.json:
        payload = result.to_dict()
        payload["inbox"] = store.inbox_payloads()
        payload["policy"] = str(policy_file)
        payload["mode"] = "offline-demo" if args.demo else "live"
        payload["sidecar"] = sidecar.name
        print(json.dumps(payload, indent=2))
        if args.once:
            return 0
    else:
        print(f"supervisor policy  {policy_file}", flush=True)
        print(f"hits               {len(result.hits)}", flush=True)
        print(f"auto-settled       {len(result.settled)}", flush=True)
        print(f"escalated          {len(result.escalated)}", flush=True)
        for debate in result.debates:
            print(
                f"- {debate.rule_id} @ {debate.node_id}: sidecar {debate.sidecar_verdict} → {debate.outcome}",
                flush=True,
            )
    if args.once:
        return 0
    app = DeckApp(adapter, ref, store, sidecar, demo=args.demo, supervisor=supervisor)
    httpd = serve(app, args.host, args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"steerdeck supervise  {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        wait_forever(httpd)
    finally:
        app.stop()
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    session = Path(args.session) if args.session else None
    McpServer(session=session, adapter=args.adapter, sidecar=_sidecar_choice(args)).serve_stdio()
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    state = args.state_dir or default_state_dir()
    inbox = Path(state) / "inbox"
    if args.session_id:
        folders = [inbox / args.session_id]
    elif inbox.exists():
        folders = [path for path in inbox.iterdir() if path.is_dir()]
    else:
        folders = []
    found = False
    for folder in folders:
        for path in sorted(folder.glob("*.json")):
            found = True
            print(path.read_text(encoding="utf-8").rstrip())
    if not found:
        print("Inbox is empty.")
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    if args.hook_command == "print-config":
        print(json.dumps(hook_config_snippet(), indent=2))
        return 0
    stdin_text = sys.stdin.read()
    output = run_claude_hook(stdin_text)
    if output:
        sys.stdout.write(output)
    return 0


def _session_arg(args: argparse.Namespace) -> str | None:
    return getattr(args, "session_flag", None) or getattr(args, "session", None)


def _resolve_session(adapter, session: str | None):
    if session:
        return adapter.resolve(Path(session))
    refs = adapter.discover()
    if not refs:
        raise SystemExit("No Claude Code sessions found. Pass a transcript path.")
    return refs[0]


def _print_tree(node, indent: int) -> None:
    pad = "  " * indent
    alerts = f"  ! {node.alerts[0].text}" if node.alerts else ""
    print(f"{pad}{node.name} [{node.status}] {node.goal}{alerts}")
    if node.current_activity:
        print(f"{pad}  activity: {node.current_activity}")
    for decision in node.decisions[-2:]:
        print(f"{pad}  why: {decision.text}")
    for child in node.children:
        _print_tree(child, indent + 1)


def _headless_demo(paths: dict[str, Path], cwd: str) -> int:
    print("OFFLINE DEMO MODE  (regex sidecar, no API keys — not production)", flush=True)
    adapter = get_adapter("claude-code")
    ref = adapter.resolve(paths["transcript"])
    tree = distill(adapter.load(ref))
    sidecar = build_sidecar("mock")
    store = SteeringStore(Path(cwd) / ".steerdeck", ref.session_id, sidecar)
    print("TREE")
    _print_tree(tree.root, 0)
    pushback = store.submit(tree, "schema", "use SQLite instead of DuckDB")
    print("\nPUSHBACK")
    verdict = pushback.review.verdict if pushback.review else "missing"
    argument = pushback.review.argument if pushback.review else ""
    print(verdict, "-", argument)
    store.withdraw(pushback.id)
    accept = store.submit(tree, "errors", "don't add a fallback here")
    print("\nACCEPT")
    verdict = accept.review.verdict if accept.review else "missing"
    argument = accept.review.argument if accept.review else ""
    print(verdict, "-", argument)
    settled = store.confirm(accept.id)
    print("\nSETTLED", settled.id, "->", paths["workspace"] / ".steerdeck" / "inbox")
    hook_in = json.dumps(
        {
            "session_id": ref.session_id,
            "cwd": cwd,
            "hook_event_name": "PreToolUse",
            "agent_id": "errors",
        }
    )
    hook_out = run_claude_hook(hook_in, state_dir=Path(cwd) / ".steerdeck")
    print("\nHOOK")
    print(hook_out)
    if not pushback.review or pushback.review.verdict != "pushback":
        return 1
    if not accept.review or accept.review.verdict != "accept":
        return 1
    if "additionalContext" not in hook_out:
        return 1
    return 0
