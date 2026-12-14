"""Lightweight Mihomo REST API client."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any


class MihomoClient:
    """HTTP wrapper for Mihomo external-controller REST API."""

    def __init__(self, base_url: str, secret: str = ""):
        self.base_url = base_url.rstrip("/")
        self.secret = secret.strip()

    def request(self, path: str, method: str = "GET", body: dict | None = None, timeout: int = 15) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        if self.secret:
            req.add_header("Authorization", f"Bearer {self.secret}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}

    def version(self) -> str:
        return str(self.request("/version", timeout=5).get("version", ""))

    def connections(self, timeout: int = 5) -> dict[str, Any]:
        return self.request("/connections", timeout=timeout)

    def proxies(self) -> dict[str, Any]:
        return self.request("/proxies").get("proxies", {})

    def group_now(self, name: str) -> str | None:
        try:
            return self.request(f"/proxies/{urllib.parse.quote(name)}").get("now")
        except Exception:
            return None

    def set_group(self, name: str, member: str) -> None:
        self.request(f"/proxies/{urllib.parse.quote(name)}", method="PUT", body={"name": member})

    def provider_nodes(self, provider: str) -> list[dict[str, Any]]:
        d = self.request(f"/providers/proxies/{urllib.parse.quote(provider)}")
        out = []
        for p in d.get("proxies", []):
            h = p.get("history") or []
            delay = h[-1].get("delay", 0) if h else 0
            out.append({"name": p["name"], "type": p["type"], "delay": delay})
        return out

    def refresh_provider(self, provider: str) -> None:
        self.request(f"/providers/proxies/{urllib.parse.quote(provider)}", method="PUT", timeout=30)

    def healthcheck_provider(self, provider: str, url: str, timeout_ms: int = 5000) -> None:
        q = urllib.parse.quote(url, safe="")
        self.request(f"/providers/proxies/{urllib.parse.quote(provider)}/healthcheck?url={q}&timeout={timeout_ms}", timeout=90)

    def healthcheck_group(self, group: str, url: str, timeout_ms: int = 6000) -> None:
        q = urllib.parse.quote(url, safe="")
        self.request(f"/group/{urllib.parse.quote(group)}/delay?url={q}&timeout={timeout_ms}", timeout=90)
