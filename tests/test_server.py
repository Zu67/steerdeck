from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from pathlib import Path

from steerdeck.adapters.claude_code import ClaudeCodeAdapter
from steerdeck.server import DeckApp, serve
from steerdeck.sidecar import MockSidecar
from steerdeck.steering import SteeringStore


def test_dashboard_api_tree_and_steering(demo_session: dict[str, Path]) -> None:
    adapter = ClaudeCodeAdapter()
    ref = adapter.resolve(demo_session["transcript"])
    store = SteeringStore(demo_session["workspace"] / ".steerdeck", ref.session_id, MockSidecar())
    app = DeckApp(adapter, ref, store, MockSidecar(), demo=True)
    httpd = serve(app, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        conn = HTTPConnection(host, port, timeout=5)
        conn.request("GET", "/")
        home = conn.getresponse()
        body = home.read().decode("utf-8")
        assert home.status == 200
        assert "steerdeck" in body

        conn.request("GET", "/api/state")
        state = json.loads(conn.getresponse().read().decode("utf-8"))
        assert state["tree"]["root"]["children"]
        assert state["sidecar"] == "mock"

        conn.request(
            "POST",
            "/api/directives",
            body=json.dumps({"target": "errors", "text": "don't add a fallback here"}),
            headers={"Content-Type": "application/json"},
        )
        directive = json.loads(conn.getresponse().read().decode("utf-8"))
        assert directive["review"]["verdict"] == "accept"

        conn.request("POST", f"/api/directives/{directive['id']}/confirm")
        settled = json.loads(conn.getresponse().read().decode("utf-8"))
        assert settled["status"] == "settled"
    finally:
        app.stop()
        httpd.shutdown()
        httpd.server_close()
