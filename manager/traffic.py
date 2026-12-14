"""1-second traffic accounting (filtered) and sustained bandwidth alert monitor."""
from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable

from manager.config_loader import HubConfig
from manager.mihomo_api import MihomoClient
from manager.notify import send_notifications


def is_real_client_proxy(conn: dict[str, Any], self_ips: set[str]) -> bool:
    """Return True only for real client outbound proxy connections."""
    meta = conn.get("metadata") or {}
    ip = meta.get("sourceIP") or ""
    if ip in self_ips:
        return False
    chains = conn.get("chains") or []
    if any(ch in ("DIRECT", "REJECT") for ch in chains):
        return False
    return True


def top_connections_summary(conns: list[dict[str, Any]], self_ips: set[str], limit: int = 5) -> str:
    rows = []
    for c in conns:
        if not is_real_client_proxy(c, self_ips):
            continue
        m = c.get("metadata") or {}
        src = m.get("sourceIP") or "?"
        host = m.get("host") or m.get("destinationIP", "")
        rows.append((
            int(c.get("download", 0)),
            src,
            host,
            c.get("rule"),
            c.get("rulePayload"),
            (c.get("chains") or ["?"])[0],
        ))
    rows.sort(reverse=True)
    out = [
        f"- [{src}] {host} · {dl / 1048576:.1f}MB · 规则 {rule} {payload or ''} · {chain}"
        for dl, src, host, rule, payload, chain in rows[:limit]
    ]
    return "\n".join(out) or "- (无活动代理连接)"


class TrafficMonitor:
    """Tracks per-device proxy traffic and fires sustained high-bandwidth alerts."""

    def __init__(
        self,
        cfg: HubConfig,
        api: MihomoClient,
        notifier: Callable[[HubConfig, str, str], list[str]] = send_notifications,
    ):
        self.cfg = cfg
        self.api = api
        self.notifier = notifier
        self.self_ips = {"127.0.0.1", "::1", cfg.nas_lan_ip, ""}
        self._dl_seen: dict[str, int] = {}
        self._prev_ts: float | None = None
        self._rates: list[tuple[float, float]] = []
        self._high_since: float | None = None
        self._last_alert: float = 0.0

    def process_snapshot(
        self,
        data: dict[str, Any],
        st: dict[str, Any],
        st_lock: threading.Lock,
        now_dt: datetime | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Process one /connections payload; returns alert dict if an alert fired."""
        now_dt = now_dt or datetime.now()
        now_ts = time.time() if now_ts is None else now_ts
        today = now_dt.strftime("%Y-%m-%d")
        month = now_dt.strftime("%Y-%m")
        conns = data.get("connections") or []

        # 1. Accurate per-device traffic accounting + midnight rollover
        with st_lock:
            t = st.setdefault("traffic", {})
            if t.get("date") != today:
                t["date"], t["today"] = today, 0
            if t.get("month") != month:
                t["month"], t["month_bytes"] = month, 0

            seen = st.setdefault("conn_seen", {})
            devs = t.setdefault("devices", {})
            hist = st.setdefault("traffic_history", {})

            for dname in list(devs):
                drec = devs[dname]
                if drec.get("date") != today:
                    drec["date"], drec["today"] = today, 0
                if drec.get("month_key") != month:
                    drec["month_key"], drec["month"] = month, 0
                if dname == "?" and (drec.get("today") or 0) == 0:
                    devs.pop(dname, None)

            alive: set[str] = set()
            total_inc = 0
            for c in conns:
                if not is_real_client_proxy(c, self.self_ips):
                    continue
                cid = str(c.get("id"))
                ip = (c.get("metadata") or {}).get("sourceIP") or "?"
                alive.add(cid)
                cur = int(c.get("download", 0)) + int(c.get("upload", 0))
                prev = seen.get(cid)
                inc = cur if prev is None else max(0, cur - prev[1])
                seen[cid] = [ip, cur]
                if inc <= 0:
                    continue
                total_inc += inc
                dname = self.cfg.devices.get(ip) or (
                    ip if ip.startswith(self.cfg.nas_lan_ip.rsplit(".", 1)[0] + ".") else "外网远程"
                )
                dev = devs.setdefault(dname, {"today": 0, "month": 0, "date": today, "month_key": month})
                dev["today"] = dev.get("today", 0) + inc
                dev["month"] = dev.get("month", 0) + inc

            if total_inc > 0:
                t["today"] = t.get("today", 0) + total_inc
                t["month_bytes"] = t.get("month_bytes", 0) + total_inc
                t["all_time"] = t.get("all_time", 0) + total_inc
                hist[today] = hist.get(today, 0) + total_inc
                if len(hist) > 60:
                    for k in sorted(hist)[:-60]:
                        hist.pop(k, None)

            for cid in list(seen):
                if cid not in alive:
                    seen.pop(cid, None)
            if len(seen) > 3000:
                seen.clear()

        # 2. Bandwidth alert evaluation (real client proxy download bytes only)
        dl_alive: set[str] = set()
        dl_delta = 0
        for c in conns:
            if not is_real_client_proxy(c, self.self_ips):
                continue
            cid = str(c.get("id"))
            dl_alive.add(cid)
            dl = int(c.get("download", 0))
            if self._prev_ts is not None:
                prev_dl = self._dl_seen.get(cid)
                dl_delta += dl if prev_dl is None else max(0, dl - prev_dl)
            self._dl_seen[cid] = dl

        for cid in list(self._dl_seen):
            if cid not in dl_alive:
                self._dl_seen.pop(cid, None)

        if self._prev_ts is not None and now_ts > self._prev_ts:
            mbs = dl_delta / (now_ts - self._prev_ts) / 1048576.0
            self._rates.append((now_ts, mbs))
        self._prev_ts = now_ts
        self._rates = [(ts, r) for ts, r in self._rates if now_ts - ts <= self.cfg.alert_window_seconds]

        recent = [r for ts, r in self._rates if now_ts - ts <= self.cfg.alert_hold_seconds]
        sustained = len(recent) >= self.cfg.alert_hold_seconds and (sum(recent) / len(recent)) >= self.cfg.alert_threshold_mbps
        if sustained:
            self._high_since = self._high_since or now_ts
        else:
            self._high_since = None

        if sustained and self._high_since and (now_ts - self._last_alert >= self.cfg.alert_cooldown_seconds):
            avg = sum(recent) / len(recent)
            peak = max(r for _, r in self._rates) if self._rates else avg
            active_gb = sum(int(c.get("download", 0)) for c in conns if is_real_client_proxy(c, self.self_ips)) / 1073741824
            title = f"⚠️ NAS 代理异常流量：{avg:.1f} MB/s"
            body = (
                f"**客户端代理下载速率在 {self.cfg.alert_hold_seconds} 秒内持续超过阈值**\n\n"
                f"- 平均：{avg:.1f} MB/s（阈值 {self.cfg.alert_threshold_mbps:.0f} MB/s）\n"
                f"- 峰值：{peak:.1f} MB/s\n"
                f"- 持续：{now_ts - self._high_since:.0f} 秒\n"
                f"- 当前活动代理连接累计：{active_gb:.2f} GB\n\n"
                f"**当前占用最多的连接**\n{top_connections_summary(conns, self.self_ips)}\n\n"
                f"检查面板：http://{self.cfg.nas_lan_ip}:{self.cfg.ui_port} → 连接"
            )
            self._last_alert = now_ts
            self.notifier(self.cfg, title, body)
            return {"title": title, "avg_mbps": round(avg, 2), "peak_mbps": round(peak, 2)}
        return None

    def start_background(self, st: dict[str, Any], st_lock: threading.Lock) -> threading.Thread:
        def _loop() -> None:
            while True:
                try:
                    snap = self.api.connections(timeout=4)
                    self.process_snapshot(snap, st, st_lock)
                except Exception:
                    time.sleep(4)
                time.sleep(1)

        th = threading.Thread(target=_loop, name="traffic-monitor", daemon=True)
        th.start()
        return th
