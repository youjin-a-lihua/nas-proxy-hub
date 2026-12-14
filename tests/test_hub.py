"""Unit tests for NAS Proxy Hub generator, traffic monitor, and watchdog."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import yaml

HUB_ROOT = Path(__file__).resolve().parent.parent
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from manager.config_loader import load_config
from manager.generator import BENCH_GROUP, BOARD_GROUP, INFO_MARK, QUOTA_MAIN_GROUP, render_all
from manager.traffic import TrafficMonitor
from manager.watchdog import (
    build_board_labels,
    check_quota,
    mirror_winner_to_other_groups,
    save_state,
)


def _load_example_cfg(tmp_dir: Path):
    return load_config(
        root=HUB_ROOT,
        env_file=HUB_ROOT / ".env.example",
        providers_file=HUB_ROOT / "config" / "providers.example.yaml",
        runtime_dir=tmp_dir / "runtime",
    )


class TestGeneratorInvariants(unittest.TestCase):
    def test_render_all_and_invariants(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _load_example_cfg(Path(td))
            outs = render_all(cfg)
            self.assertTrue(outs["mihomo"].is_file())
            self.assertTrue((cfg.ui_dir / "default.conf").is_file())
            self.assertTrue((cfg.ui_dir / "config.js").is_file())

            mcfg = yaml.safe_load(outs["mihomo"].read_text(encoding="utf-8"))

            # 1. All providers use proxy: DIRECT & hostnames in top DIRECT rules
            providers = mcfg["proxy-providers"]
            self.assertGreaterEqual(len(providers), 5)
            for pname, pval in providers.items():
                self.assertEqual(pval.get("proxy"), "DIRECT", f"provider {pname} missing proxy: DIRECT")

            rules = mcfg["rules"]
            for host in ("sub.example.com", "backup.example.com", "clean.example.com"):
                self.assertIn(f"DOMAIN,{host},DIRECT", rules[:25])

            # 2. 14 remote-ss REJECT isolation rules
            remote_iso = [r for r in rules if "IN-NAME,remote-ss" in r]
            self.assertEqual(len(remote_iso), 14)

            # 3. Rule audit: 0 exact dups, 0 shadowed/conflicting domain rules, 0 non-AND IP-CIDR without no-resolve
            seen_exact, seen_domain_t, seen_suffix_t, seen_kw_t = set(), {}, {}, []
            for r in rules:
                parts = r.split(",")
                rtype = parts[0]
                if rtype in ("AND", "MATCH"):
                    continue
                target = parts[2] if len(parts) > 2 else ""
                self.assertNotIn(r, seen_exact, f"Duplicate rule: {r}")
                seen_exact.add(r)
                if rtype in ("IP-CIDR", "IP-CIDR6"):
                    self.assertIn("no-resolve", parts[3:], f"Missing no-resolve: {r}")
                if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
                    vlow = parts[1].lower()
                    hit_t = seen_domain_t.get(vlow) if rtype == "DOMAIN" else None
                    if hit_t is None:
                        labels = vlow.split(".")
                        for i in range(len(labels)):
                            cand = ".".join(labels[i:])
                            if cand in seen_suffix_t:
                                hit_t = seen_suffix_t[cand]
                                break
                    if hit_t is None:
                        for kw, kt in seen_kw_t:
                            if kw in vlow:
                                hit_t = kt
                                break
                    self.assertIsNone(hit_t, f"Shadowed rule: {r} by target {hit_t}")
                    if rtype == "DOMAIN":
                        seen_domain_t[vlow] = target
                    else:
                        seen_suffix_t[vlow] = target
                elif rtype == "DOMAIN-KEYWORD":
                    seen_kw_t.append((parts[1].lower(), target))

            # 4. GEOIP,CN,DIRECT only at second-to-last line & gov.cn/edu.cn at top
            geoip_indices = [i for i, r in enumerate(rules) if r == "GEOIP,CN,DIRECT"]
            self.assertEqual(geoip_indices, [len(rules) - 2])
            self.assertEqual(rules[-1], "MATCH,Final")
            self.assertIn("DOMAIN-SUFFIX,gov.cn,DIRECT", rules[:30])
            self.assertIn("DOMAIN-SUFFIX,edu.cn,DIRECT", rules[:30])

            # 5. YouTube keywords before DOMAIN-KEYWORD,google,Google
            idx_yt_kw = rules.index("DOMAIN-KEYWORD,youtube,YouTube")
            idx_gv_kw = rules.index("DOMAIN-KEYWORD,googlevideo,YouTube")
            idx_gg_kw = rules.index("DOMAIN-KEYWORD,google,Google")
            self.assertLess(idx_gv_kw, idx_gg_kw)
            self.assertLess(idx_yt_kw, idx_gg_kw)

            # 6. Proxy group defaults & AI干净出口 excludes HK
            groups = {g["name"]: g for g in mcfg["proxy-groups"]}
            self.assertIn(QUOTA_MAIN_GROUP, groups)
            self.assertIn(BENCH_GROUP, groups)
            self.assertEqual(groups["Apple"]["proxies"][0], "DIRECT")
            self.assertEqual(groups["Apple Push"]["proxies"][0], "DIRECT")
            self.assertNotIn("HK", groups["AI干净出口"]["proxies"])
            self.assertNotIn("HK自动", groups["AI干净出口"]["proxies"])

            # 7. Client profile invariants
            for kind in ("nas", "nas-ios", "nas-gaming"):
                pdoc = yaml.safe_load(outs[kind].read_text(encoding="utf-8"))
                pgroups = pdoc["proxy-groups"]
                gmap = {g["name"]: g for g in pgroups}
                self.assertEqual(gmap["PROXY"]["proxies"][0], "NAS-自动")
                for expected_label in ("NAS-主力池", "NAS-干净出口", "NAS-备用1", "NAS-日本"):
                    self.assertIn(expected_label, gmap["PROXY"]["proxies"])
                self.assertEqual(gmap["NAS-自动"]["interval"], 60)
                self.assertTrue(gmap["NAS-自动"]["lazy"])
                self.assertEqual(pgroups[-1]["name"], BOARD_GROUP)
                for gname in ("PROXY", "Apple商店"):
                    if gname in gmap:
                        self.assertFalse(any(str(x).startswith(INFO_MARK) for x in gmap[gname]["proxies"]))
                flt = pdoc["dns"]["fake-ip-filter"]
                self.assertIn("*.gov.cn", flt)
                self.assertIn("*.edu.cn", flt)
                self.assertIn("nas.example.com", flt)


class TestTrafficAndWatchdog(unittest.TestCase):
    def test_traffic_filtering_rollover_and_alert(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _load_example_cfg(Path(td))
            alerts = []
            mon = TrafficMonitor(cfg, api=None, notifier=lambda c, t, b: alerts.append((t, b)) or ["smtp"])
            st = {
                "traffic": {
                    "date": "2026-12-13",
                    "today": 999999,
                    "month": "2026-12",
                    "month_bytes": 999999,
                    "devices": {
                        "手机": {"today": 50000000, "month": 50000000, "date": "2026-12-13", "month_key": "2026-12"},
                        "?": {"today": 100, "month": 100, "date": "2026-12-13"},
                    },
                }
            }
            lock = threading.Lock()
            now_dt = datetime(2026, 12, 14, 0, 5, 0)

            # Snapshot includes: self IP (ignored), DIRECT (ignored), and real client proxy connection
            def make_snap(dl_client: int):
                return {
                    "connections": [
                        {"id": "self", "download": dl_client, "upload": 0, "chains": ["P2"], "metadata": {"sourceIP": "127.0.0.1"}},
                        {"id": "dir", "download": dl_client, "upload": 0, "chains": ["DIRECT"], "metadata": {"sourceIP": "192.168.1.9"}},
                        {"id": "c1", "download": dl_client, "upload": 0, "chains": ["P2"], "metadata": {"sourceIP": "192.168.1.9", "host": "dl.example.com"}},
                    ]
                }

            # Rollover resets yesterday's 手机 and removes empty "?"
            mon.process_snapshot(make_snap(0), st, lock, now_dt=now_dt, now_ts=1000.0)
            self.assertEqual(st["traffic"]["devices"]["手机"]["today"], 0)
            self.assertEqual(st["traffic"]["devices"]["手机"]["date"], "2026-12-14")
            self.assertNotIn("?", st["traffic"]["devices"])
            self.assertEqual(st["traffic"]["today"], 0)

            # Simulate 6 seconds at 25 MB/s -> exceeds 20 MB/s for >= 5s -> alert fires once
            total_dl = 0
            for sec in range(1, 7):
                total_dl += 25 * 1048576
                mon.process_snapshot(make_snap(total_dl), st, lock, now_dt=now_dt, now_ts=1000.0 + sec)

            self.assertEqual(len(alerts), 1)
            self.assertEqual(st["traffic"]["today"], total_dl)
            self.assertEqual(st["traffic"]["devices"]["Windows"]["today"], total_dl)

    def test_quota_rotation_mirror_and_save_state_merge(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _load_example_cfg(Path(td))

            class FakeAPI:
                def __init__(self):
                    self.groups = {QUOTA_MAIN_GROUP: "POOL1主力"}
                    self.calls = []

                def group_now(self, name):
                    return self.groups.get(name)

                def set_group(self, name, member):
                    self.groups[name] = member
                    self.calls.append((name, member))

                def provider_nodes(self, prov):
                    if prov == "pool2":
                        return [{"name": "🇸🇬新加坡03", "type": "ss", "delay": 40}]
                    if prov == "pool3":
                        return [{"name": "M3 🇸🇬新加坡03", "type": "ss", "delay": 45}]
                    return [{"name": "M1 🇸🇬新加坡03", "type": "ss", "delay": 42}]

            api = FakeAPI()
            usage_data = {
                "pool1": {"remain_gb": 5.0, "total_gb": 1000.0},
                "pool2": {"remain_gb": 400.0, "total_gb": 500.0},
                "pool3": {"remain_gb": 900.0, "total_gb": 1000.0},
            }
            with patch("manager.watchdog.send_notifications", return_value=[]):
                target = check_quota(cfg, api, usage_data=usage_data)
            self.assertEqual(target, "POOL3主力")
            self.assertEqual(api.groups[QUOTA_MAIN_GROUP], "POOL3主力")

            mirror_winner_to_other_groups(cfg, api, "POOL1主力", "🇸🇬新加坡03")
            self.assertIn(("POOL2优选", "🇸🇬新加坡03"), api.calls)
            self.assertIn(("POOL3优选", "M3 🇸🇬新加坡03"), api.calls)

            # save_state merges external disk bench records instead of overwriting
            st_disk = {"bench": [{"at": "2026-12-14T12:30:00", "results": [{"name": "n1", "mbps": 15.0}]}]}
            cfg.state_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.state_path.write_text(json.dumps(st_disk), encoding="utf-8")

            st_mem = {"traffic": {"today": 123}, "bench": []}
            save_state(cfg.state_path, st_mem, threading.Lock())
            saved = json.loads(cfg.state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["bench"]), 1)
            self.assertEqual(saved["bench"][0]["at"], "2026-12-14T12:30:00")

            # build_board_labels skips yesterday's devices
            labels = build_board_labels(
                cfg,
                {
                    "traffic": {
                        "date": datetime.now().strftime("%Y-%m-%d"),
                        "today": 1073741824,
                        "month_bytes": 2147483648,
                        "devices": {
                            "手机": {"today": 536870912, "date": "2000-01-01"},
                            "Windows": {"today": 1073741824, "date": datetime.now().strftime("%Y-%m-%d")},
                        },
                    }
                },
                usage_data,
                "pool3",
            )
            joined = "\n".join(labels)
            self.assertIn("Win 1.00G", joined)
            self.assertNotIn("手机", joined)
            self.assertIn("主力3(主)", joined)


if __name__ == "__main__":
    unittest.main()
