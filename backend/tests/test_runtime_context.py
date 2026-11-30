from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ax_model_manager.app import runtime_context


class _PropsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"default_generation_settings": {"n_ctx": 32768}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # noqa: A003
        return


def test_runtime_context_reads_props() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PropsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert runtime_context(server.server_port) == 32768
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_context_handles_missing_port() -> None:
    assert runtime_context(None) is None
    assert runtime_context(1) is None
