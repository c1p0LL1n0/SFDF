"""HTTP entrypoint for the Exposure stage-2 service.

Standard library only. Binds 0.0.0.0 on $PORT (default 8080) and delegates
every request to exposure.Service, which durably commits (SQLite WAL +
synchronous=FULL) before any response is sent.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from exposure import HtmlPage, Service

DB_PATH = os.environ.get("EXPOSURE_DB", "/app/data/exposure.db")

_service: Service | None = None


def get_service() -> Service:
    global _service
    if _service is None:
        parent = os.path.dirname(DB_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _service = Service(DB_PATH)
    return _service


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ExposureStage2/1.0"

    # Silence default stderr logging per request.
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send(self, status: int, payload) -> None:
        if payload is None:
            body = b""
            content_type = None
        elif isinstance(payload, HtmlPage):
            body = str(payload).encode("utf-8")
            content_type = "text/html; charset=utf-8"
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802
        split = urlsplit(self.path)
        try:
            status, payload = get_service().handle_get(split.path, self.headers, split.query)
        except Exception:
            status, payload = 500, {"error": {"code": "internal_error", "message": "internal_error"}}
        self._send(status, payload)

    def do_POST(self) -> None:  # noqa: N802
        split = urlsplit(self.path)
        raw = self._read_body()
        try:
            status, payload = get_service().handle_post(split.path, self.headers, raw)
        except Exception:
            status, payload = 500, {"error": {"code": "internal_error", "message": "internal_error"}}
        self._send(status, payload)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = Server(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
