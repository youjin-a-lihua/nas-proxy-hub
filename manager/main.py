"""Unified entrypoint for proxy-manager daemon and CLI utilities."""
from __future__ import annotations

import argparse
import threading
import time

from manager.config_loader import load_config
from manager.generator import render_all
from manager.mihomo_api import MihomoClient
from manager.notify import send_notifications
from manager.server import start_sub_server
from manager.traffic import TrafficMonitor
from manager.watchdog import (
    build_report,
    load_state,
    run_bench,
    run_selftest,
    run_watchdog_loop,
    save_state,
    sync_usage,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="NAS Proxy Hub Manager")
    parser.add_argument("--render", action="store_true", help="Render Mihomo/client/UI configs and exit")
    parser.add_argument("--selftest", action="store_true", help="Run health checks against live Mihomo")
    parser.add_argument("--bench", action="store_true", help="Run one active-provider speedtest now")
    parser.add_argument("--sync-usage", action="store_true", help="Sync provider usage and update profiles")
    parser.add_argument("--report", nargs="?", const=24, type=int, help="Print operational summary report")
    parser.add_argument("--test-notify", action="store_true", help="Send a test notification")
    args = parser.parse_args()

    cfg = load_config()
    if args.render:
        outs = render_all(cfg)
        for k, v in outs.items():
            print(f"[render] {k} -> {v}")
        return 0

    api = MihomoClient(cfg.mihomo_api_url, cfg.mihomo_api_secret)

    if args.selftest:
        return run_selftest(cfg, api)

    if args.test_notify:
        sent = send_notifications(cfg, "NAS Proxy Hub 测试通知", "这是一条测试消息，通知通道配置正常。")
        print("Sent via:", sent)
        return 0 if sent else 1

    if args.report is not None:
        print(build_report(cfg, api, hours=args.report))
        return 0

    st = load_state(cfg.state_path)
    st_lock = threading.Lock()

    if args.sync_usage:
        labels = sync_usage(cfg, api, st, st_lock)
        print("Synced labels:", labels)
        return 0

    if args.bench:
        run_bench(cfg, api, st, st_lock)
        save_state(cfg.state_path, st, st_lock)
        return 0

    # Daemon mode: ensure configs exist, start sub server & traffic monitor, wait briefly for Mihomo, run watchdog
    render_all(cfg)
    start_sub_server(cfg)

    for _ in range(15):
        try:
            api.version()
            break
        except Exception:
            time.sleep(2)

    monitor = TrafficMonitor(cfg, api)
    monitor.start_background(st, st_lock)
    run_watchdog_loop(cfg, api, st, st_lock)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
