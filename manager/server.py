"""Built-in subscription profile HTTP server with dynamic subscription-userinfo header."""
from __future__ import annotations

import json
import os
import posixpath
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from manager.config_loader import HubConfig


def start_sub_server(cfg: HubConfig) -> ThreadingHTTPServer:
    root_dir = cfg.profiles_dir
    head_path = cfg.usage_head_path

    def load_head() -> tuple[str | None, int | None]:
        try:
            d = json.loads(head_path.read_text(encoding="utf-8"))
            if d.get("userinfo"):
                return d["userinfo"], d.get("interval", 1)
        except Exception:
            pass
        return None, None

    class Handler(BaseHTTPRequestHandler):
        server_version = "nas-proxy-hub/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            print(f"[sub] [{self.address_string()}] {fmt % args}", flush=True)

        def _send(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve(self, head_only: bool = False) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path == "/":
                path = "/nas.yaml"
            path = posixpath.normpath(path).lstrip("/")
            if ".." in path:
                return self._send(403, b"forbidden")
            name = os.path.basename(path)
            if name.startswith(".") or ".bak" in name or not name.endswith((".yaml", ".yml")):
                return self._send(403, b"forbidden")
            full = Path(root_dir) / path
            if not full.is_file():
                return self._send(404, b"not found")
            body = full.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/yaml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            ui, interval = load_head()
            if ui:
                self.send_header("subscription-userinfo", ui)
                self.send_header("profile-update-interval", str(interval or 1))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def do_GET(self) -> None:
            self._serve(head_only=False)

        def do_HEAD(self) -> None:
            self._serve(head_only=True)

    srv = ThreadingHTTPServer((cfg.nas_lan_ip, cfg.sub_port), Handler)
    th = threading.Thread(target=srv.serve_forever, name="sub-http", daemon=True)
    th.start()
    print(f"[sub] serving {root_dir} on {cfg.nas_lan_ip}:{cfg.sub_port}", flush=True)
    return srv
