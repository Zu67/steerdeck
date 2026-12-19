import json
from io import StringIO
from pathlib import Path

from steerdeck.cli import main
from steerdeck.mcp_server import McpServer, _write_message


def test_inspect_steer_review_json(demo_session: dict[str, Path], capsys) -> None:
    session = str(demo_session["transcript"])
    assert main(["inspect", session, "--json"]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["tree"]["root"]["children"]
    assert any(alert["level"] == "drift" for alert in snapshot["alerts"])

    assert (
        main(
            [
                "steer",
                session,
                "--target",
                "errors",
                "--directive",
                "don't add a fallback here",
                "--json",
                "--sidecar",
                "mock",
            ]
        )
        == 0
    )
    directive = json.loads(capsys.readouterr().out)
    assert directive["review"]["verdict"] == "accept"

    assert main(["review", session, "--id", directive["id"], "--action", "confirm", "--json"]) == 0
    settled = json.loads(capsys.readouterr().out)
    assert settled["status"] == "settled"


def test_mcp_tools_round_trip(demo_session: dict[str, Path]) -> None:
    server = McpServer(session=demo_session["transcript"], sidecar="mock")
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "steerdeck"
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {"get_intent_tree", "list_drift_alerts", "propose_steering", "resolve_steering"}

    tree = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_intent_tree", "arguments": {}},
        }
    )
    payload = json.loads(tree["result"]["content"][0]["text"])
    assert payload["tree"]["root"]["id"] == "root"

    alerts = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_drift_alerts", "arguments": {}},
        }
    )
    alert_payload = json.loads(alerts["result"]["content"][0]["text"])
    assert alert_payload["alerts"]

    proposed = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "propose_steering",
                "arguments": {"target": "schema", "directive": "use SQLite instead of DuckDB"},
            },
        }
    )
    directive = json.loads(proposed["result"]["content"][0]["text"])
    assert directive["review"]["verdict"] == "pushback"

    resolved = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "resolve_steering",
                "arguments": {"id": directive["id"], "action": "withdraw"},
            },
        }
    )
    withdrawn = json.loads(resolved["result"]["content"][0]["text"])
    assert withdrawn["status"] == "withdrawn"


def test_mcp_stdio_framing() -> None:
    buf = StringIO()
    _write_message(buf, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
    raw = buf.getvalue()
    assert raw.startswith("Content-Length:")
    assert '"ok": true' in raw


def test_supervise_demo_once(tmp_path: Path, capsys) -> None:
    code = main(["supervise", "--demo", "--once", "--json", "--dir", str(tmp_path / "sup")])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    outcomes = {item["rule_id"]: item["outcome"] for item in payload["debates"]}
    assert outcomes["no-silent-fallback"] == "auto_settled"
    assert outcomes["leave-auth"] == "escalated"
    assert payload["inbox"]
    assert payload["mode"] == "offline-demo"
    assert payload["sidecar"] == "mock"
