from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ax_model_manager import app as app_module


class _Handler(BaseHTTPRequestHandler):
    bundle = "index-abc123.js"
    script = 'const a=1; detectServerContext(); document.execCommand("copy");'

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith(".js"):
            body = self.script.encode()
            content_type = "application/javascript"
        else:
            body = f'<script src="/assets/{self.bundle}"></script>'.encode()
            content_type = "text/html"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # noqa: A003
        return


def _serve() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_litewebui_status_detects_current_build() -> None:
    server = _serve()
    try:
        app_module._litewebui_cache.update(
            bundle=None, expires_at=0.0, payload=None
        )
        status = app_module.litewebui_status(f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
        server.server_close()

    assert status["installed"] is True
    assert status["bundle"] == "index-abc123.js"
    assert status["features"] == {"context_detect": True, "copy_fallback": True}
    assert status["detail"] == "ok"


def test_litewebui_status_flags_outdated_build() -> None:
    original = _Handler.script
    _Handler.script = "const a=1;"
    server = _serve()
    try:
        app_module._litewebui_cache.update(
            bundle=None, expires_at=0.0, payload=None
        )
        status = app_module.litewebui_status(f"http://127.0.0.1:{server.server_port}")
    finally:
        _Handler.script = original
        server.shutdown()
        server.server_close()

    assert status["installed"] is True
    assert status["features"]["context_detect"] is False
    assert "context_detect" in status["detail"]


def test_litewebui_status_reports_missing_deployment() -> None:
    app_module._litewebui_cache.update(bundle=None, expires_at=0.0, payload=None)
    status = app_module.litewebui_status("http://127.0.0.1:1")
    assert status["installed"] is False
    assert "18100" in status["url"]
