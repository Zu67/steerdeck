"""Minimal MCP stdio server for agent-driven inspect and steering."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from steerdeck.control import SessionControl

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "get_intent_tree",
        "description": "Return the live Tree of Intent for a Claude Code session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": "Transcript path. Optional if the server was started with --session.",
                }
            },
        },
    },
    {
        "name": "list_drift_alerts",
        "description": "List drift and warning alerts distilled from the live tree.",
        "inputSchema": {
            "type": "object",
            "properties": {"session": {"type": "string"}},
        },
    },
    {
        "name": "propose_steering",
        "description": "Submit a steering directive for sidecar review. Does not pause the worker.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "target": {"type": "string", "description": "root or a subagent node id"},
                "directive": {"type": "string"},
            },
            "required": ["directive"],
        },
    },
    {
        "name": "resolve_steering",
        "description": "Confirm, revise, or withdraw a reviewed directive.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "id": {"type": "string"},
                "action": {"type": "string", "enum": ["confirm", "revise", "withdraw"]},
                "text": {"type": "string"},
            },
            "required": ["id", "action"],
        },
    },
]


class McpServer:
    def __init__(
        self,
        session: Path | None = None,
        adapter: str = "claude-code",
        sidecar: str | None = None,
    ) -> None:
        self.session = session
        self.adapter = adapter
        self.sidecar = sidecar

    def serve_stdio(self) -> None:
        while True:
            message = _read_message(sys.stdin)
            if message is None:
                return
            response = self.handle(message)
            if response is not None:
                _write_message(sys.stdout, response)

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        msg_id = message.get("id")
        if method == "initialize":
            return _result(
                msg_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "steerdeck", "version": "0.3.0"},
                },
            )
        if method == "notifications/initialized" or method is None and "result" in message:
            return None
        if method == "ping":
            return _result(msg_id, {})
        if method == "tools/list":
            return _result(msg_id, {"tools": TOOLS})
        if method == "tools/call":
            params = message.get("params") or {}
            try:
                payload = self.call_tool(str(params.get("name") or ""), params.get("arguments") or {})
                return _result(
                    msg_id,
                    {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": False},
                )
            except Exception as exc:
                return _result(
                    msg_id,
                    {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                )
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Unknown method {method}"},
        }

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        control = SessionControl(
            arguments.get("session") or self.session,
            adapter_name=self.adapter,
            sidecar_name=self.sidecar,
        )
        if name == "get_intent_tree":
            snapshot = control.inspect()
            return {"tree": snapshot["tree"], "session_id": snapshot["session_id"]}
        if name == "list_drift_alerts":
            return {"alerts": control.inspect()["alerts"]}
        if name == "propose_steering":
            return control.steer(str(arguments.get("target") or "root"), str(arguments.get("directive") or ""))
        if name == "resolve_steering":
            return control.review(
                str(arguments.get("id") or ""),
                str(arguments.get("action") or ""),
                arguments.get("text"),
            )
        raise ValueError(f"Unknown tool {name}")


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _read_message(stdin) -> dict[str, Any] | None:
    header = ""
    while True:
        line = stdin.readline()
        if line == "":
            return None
        if line in {"\n", "\r\n"}:
            break
        header += line
        if header.strip().startswith("{"):
            return json.loads(header)
    length = 0
    for raw in header.splitlines():
        if raw.lower().startswith("content-length:"):
            length = int(raw.split(":", 1)[1].strip())
    if length <= 0:
        return None
    body = stdin.read(length)
    if not body:
        return None
    data = json.loads(body)
    return data if isinstance(data, dict) else None


def _write_message(stdout, payload: dict[str, Any]) -> None:
    body = json.dumps(payload)
    stdout.write(f"Content-Length: {len(body.encode('utf-8'))}\r\n\r\n{body}")
    stdout.flush()
