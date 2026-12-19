"""Local dashboard and JSON API. Stdlib only."""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from steerdeck.adapters.base import SessionAdapter
from steerdeck.intent import distill
from steerdeck.models import SessionRef, TreeOfIntent
from steerdeck.sidecar import Sidecar
from steerdeck.steering import SteeringStore
from steerdeck.supervisor import Supervisor, load_supervisor_snapshot

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger("steerdeck.server")
SUPERVISOR_BACKOFF = (0.4, 1.0, 2.0, 5.0, 10.0)
MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


class DeckApp:
    def __init__(
        self,
        adapter: SessionAdapter,
        ref: SessionRef,
        store: SteeringStore,
        sidecar: Sidecar,
        demo: bool = False,
        supervisor: Supervisor | None = None,
    ) -> None:
        self.adapter = adapter
        self.ref = ref
        self.store = store
        self.sidecar = sidecar
        self.demo = demo
        self.supervisor = supervisor
        self._lock = threading.Lock()
        self._tree: TreeOfIntent | None = None
        self._fingerprint = ""
        self._supervised_fingerprint = ""
        self._subscribers: list[threading.Event] = []
        self._stop = threading.Event()
        self._backoff_index = 0
        self._backoff_schedule = SUPERVISOR_BACKOFF
        self._poll = self._backoff_schedule[0]
        self.refresh()

    def refresh(self) -> TreeOfIntent:
        bundle = self.adapter.load(self.ref)
        tree = distill(bundle)
        fingerprint = self.adapter.fingerprint(self.ref)
        with self._lock:
            self._tree = tree
            self._fingerprint = fingerprint
        return tree

    def tree(self) -> TreeOfIntent:
        with self._lock:
            if self._tree is None:
                return self.refresh()
            return self._tree

    def watch_loop(self) -> None:
        while not self._stop.wait(self._poll):
            try:
                fingerprint = self.adapter.fingerprint(self.ref)
            except OSError:
                continue
            need_reload = fingerprint != self._fingerprint
            need_supervise = self.supervisor is not None and fingerprint != self._supervised_fingerprint
            if not need_reload and not need_supervise:
                continue
            if need_reload:
                try:
                    bundle = self.adapter.load(self.ref)
                    tree = distill(bundle)
                except Exception:
                    logger.exception("Failed to reload session %s", self.ref.session_id)
                    continue
                with self._lock:
                    self._tree = tree
                    self._fingerprint = fingerprint
            else:
                tree = self.tree()
            if need_supervise:
                try:
                    self.supervisor.run_once(tree)
                except Exception:
                    logger.exception(
                        "Supervisor pass failed for %s; retrying without advancing supervised fingerprint",
                        self.ref.session_id,
                    )
                    self._bump_backoff()
                    self._broadcast()
                    continue
                self._reset_backoff()
                with self._lock:
                    self._supervised_fingerprint = fingerprint
            self._broadcast()

    def _bump_backoff(self) -> None:
        steps = self._backoff_schedule
        self._backoff_index = min(self._backoff_index + 1, len(steps) - 1)
        self._poll = steps[self._backoff_index]

    def _reset_backoff(self) -> None:
        self._backoff_index = 0
        self._poll = self._backoff_schedule[0]

    def stop(self) -> None:
        self._stop.set()
        self._broadcast()

    def subscribe(self) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._subscribers.append(event)
        return event

    def unsubscribe(self, event: threading.Event) -> None:
        with self._lock:
            if event in self._subscribers:
                self._subscribers.remove(event)

    def _broadcast(self) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for event in subscribers:
            event.set()

    def snapshot(self) -> dict[str, Any]:
        tree = self.tree()
        return {
            "tree": tree.to_dict(),
            "directives": [item.to_dict() for item in self.store.list()],
            "inbox": self.store.inbox_payloads(),
            "sidecar": self.sidecar.name,
            "demo": self.demo,
            "supervisor": load_supervisor_snapshot(self.store.state_dir, self.ref.session_id),
        }


def serve(app: DeckApp, host: str, port: int) -> ThreadingHTTPServer:
    handler = _make_handler(app)
    httpd = ThreadingHTTPServer((host, port), handler)
    watcher = threading.Thread(target=app.watch_loop, name="steerdeck-watch", daemon=True)
    watcher.start()
    return httpd


def _make_handler(app: DeckApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                self._json(200, {"ok": True})
                return
            if parsed.path == "/api/state":
                app.refresh()
                self._json(200, app.snapshot())
                return
            if parsed.path == "/api/tree":
                self._json(200, app.tree().to_dict())
                return
            if parsed.path == "/api/events":
                self._sse()
                return
            if parsed.path in {"/", "/index.html"}:
                self._static("index.html")
                return
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            rel = parsed.path.lstrip("/")
            self._static(rel)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            body = self._read_json()
            try:
                if parsed.path == "/api/directives":
                    tree = app.refresh()
                    directive = app.store.submit(
                        tree,
                        str(body.get("target") or "root"),
                        str(body.get("text") or ""),
                    )
                    app._broadcast()
                    self._json(200, directive.to_dict())
                    return
                if parsed.path.startswith("/api/directives/") and parsed.path.endswith("/confirm"):
                    directive_id = parsed.path.split("/")[3]
                    directive = app.store.confirm(directive_id)
                    from steerdeck.supervisor import SupervisorLog

                    SupervisorLog(app.store.state_dir, app.ref.session_id).mark_outcome(directive_id, "human_confirmed")
                    app._broadcast()
                    self._json(200, directive.to_dict())
                    return
                if parsed.path.startswith("/api/directives/") and parsed.path.endswith("/withdraw"):
                    directive_id = parsed.path.split("/")[3]
                    directive = app.store.withdraw(directive_id)
                    from steerdeck.supervisor import SupervisorLog

                    SupervisorLog(app.store.state_dir, app.ref.session_id).mark_outcome(directive_id, "human_withdrawn")
                    app._broadcast()
                    self._json(200, directive.to_dict())
                    return
                if parsed.path.startswith("/api/directives/") and parsed.path.endswith("/revise"):
                    directive_id = parsed.path.split("/")[3]
                    tree = app.refresh()
                    directive = app.store.revise(tree, directive_id, str(body.get("text") or ""))
                    app._broadcast()
                    self._json(200, directive.to_dict())
                    return
            except KeyError as exc:
                self._json(404, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - surfaced to the UI
                self._json(500, {"error": str(exc)})
                return
            self._json(404, {"error": "not found"})

        def _sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            event = app.subscribe()
            try:
                self._sse_send(app.snapshot())
                while not app._stop.is_set():
                    triggered = event.wait(timeout=15)
                    event.clear()
                    if app._stop.is_set():
                        break
                    if triggered:
                        app.refresh()
                        self._sse_send(app.snapshot())
                    else:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            finally:
                app.unsubscribe(event)

        def _sse_send(self, payload: dict[str, Any]) -> None:
            data = json.dumps(payload)
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()

        def _static(self, rel: str) -> None:
            path = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in path.parents and path != STATIC_DIR:
                self._json(403, {"error": "forbidden"})
                return
            if not path.is_file():
                self._json(404, {"error": "not found"})
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", MIME.get(path.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}
            return data if isinstance(data, dict) else {}

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def wait_forever(httpd: ThreadingHTTPServer) -> None:
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


# Imported by tests that want a short pause without depending on time in production paths.
def _sleep(seconds: float) -> None:
    time.sleep(seconds)
