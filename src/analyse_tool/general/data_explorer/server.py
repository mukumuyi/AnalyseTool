"""data_explorer のローカル HTTP サーバー（標準ライブラリの `http.server` だけで作る）。

`/`（index.html）・`/static/*`（JS/CSS と plotly.js）・`/api/meta`・`/api/chart`・`/api/save` を配信する。
安全対策（design.md「サーバーの安全対策」）: Host ヘッダの検査、POST は JSON とトークンだけ、Origin の検査。
静的ファイルを読んで返す処理は HTTP の配信そのものなので、ここに置く（I/O は io.py 経由という原則の例外）。
"""

from __future__ import annotations

import http.server
import json
import os
import secrets
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from analyse_tool.general.data_explorer.visualize import index_html

STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_FILES = {
    "explorer.js": "text/javascript; charset=utf-8",
    "explorer_core.js": "text/javascript; charset=utf-8",
    "explorer.css": "text/css; charset=utf-8",
}
_MAX_BODY = 10 * 1024 * 1024


def _plotly_js_path() -> Path:
    import plotly

    return Path(plotly.__file__).resolve().parent / "package_data" / "plotly.min.js"


class ExplorerServer(http.server.ThreadingHTTPServer):
    """待ち受けアドレスは 127.0.0.1 のみ。`explorer` は起動後に設定する（bind を先に行うため）。"""

    daemon_threads = True
    # POSIX は既定の SO_REUSEADDR を残す（止めた直後に起動し直せる）。Windows は使用中でも bind が通るので外す。
    allow_reuse_address = os.name != "nt"

    def __init__(self, port: int) -> None:
        self.explorer: Any = None
        self.token = secrets.token_urlsafe(24)
        super().__init__(("127.0.0.1", port), _Handler, bind_and_activate=False)
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    @property
    def port(self) -> int:
        return int(self.server_address[1])


def bind_server(port: int) -> ExplorerServer:
    """ソケットだけを確保（bind・listen）したサーバーを返す（`serve_forever()` はまだ呼ばない）。"""
    return ExplorerServer(port)


def build_server(explorer: Any, port: int) -> ExplorerServer:
    """`explorer` を配信するサーバーを作る（bind 済み・未待ち受け）。"""
    server = bind_server(port)
    server.explorer = explorer
    return server


def server_url(server: ExplorerServer) -> str:
    return f"http://127.0.0.1:{server.port}/"


class _Handler(http.server.BaseHTTPRequestHandler):
    server: ExplorerServer

    def log_message(self, format: str, *args: object) -> None:
        pass

    # --- 検査 ---------------------------------------------------------------

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        port = self.server.port
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        port = self.server.port
        return origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")

    # --- 応答 ---------------------------------------------------------------

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        request_id: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if request_id is not None:
            self.send_header("X-Explorer-Request-Id", request_id)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self, status: int, data: Any, *, request_id: str | None = None
    ) -> None:
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(
            status, body, "application/json; charset=utf-8", request_id=request_id
        )

    def do_GET(self) -> None:
        if not self._host_ok():
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        path = urlsplit(self.path).path
        explorer = self.server.explorer
        if path in ("/", "/index.html"):
            html = index_html(explorer.meta(), self.server.token)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/meta":
            self._send_json(200, explorer.meta())
        elif path == "/static/plotly.min.js":
            self._send(
                200, _plotly_js_path().read_bytes(), "text/javascript; charset=utf-8"
            )
        elif path.startswith("/static/") and path[len("/static/") :] in _STATIC_FILES:
            name = path[len("/static/") :]
            self._send(200, (STATIC_DIR / name).read_bytes(), _STATIC_FILES[name])
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        if not self._host_ok() or not self._origin_ok():
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send(415, b"unsupported media type", "text/plain; charset=utf-8")
            return
        if not secrets.compare_digest(
            self.headers.get("X-Explorer-Token") or "", self.server.token
        ):
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > _MAX_BODY:
            self._send(400, b"bad request", "text/plain; charset=utf-8")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, b"bad request", "text/plain; charset=utf-8")
            return
        path = urlsplit(self.path).path
        explorer = self.server.explorer
        if path == "/api/chart":
            if getattr(explorer, "timing", None) is None:
                self._send_json(200, explorer.chart(payload))
            else:
                request_id = uuid4().hex
                self._send_json(
                    200,
                    explorer.chart(payload, request_id=request_id),
                    request_id=request_id,
                )
        elif path == "/api/save":
            self._send_json(200, explorer.save(payload))
        elif path == "/api/sql/preview":
            self._send_json(200, explorer.preview_sql(payload))
        elif path == "/api/sql/apply":
            self._send_json(200, explorer.apply_sql(payload))
        elif path == "/api/sql/cancel":
            self._send_json(200, explorer.cancel_sql())
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")
