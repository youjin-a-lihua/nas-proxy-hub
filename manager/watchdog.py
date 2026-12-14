"""Watchdog, active-hour speedtest, quota rotation, and subscription usage sync."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from manager.config_loader import HubConfig
from manager.generator import BENCH_GROUP, BOARD_GROUP, INFO_MARK, QUOTA_MAIN_GROUP
from manager.mihomo_api import MihomoClient
from manager.notify import send_notifications

PROBE_URLS = [
    ("https://cp.cloudflare.com/generate_204", (200, 204)),
    ("https://1.1.1.1/cdn-cgi/trace", (200,)),
]
BENCH_TARGETS = [
    ("google", "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"),
    ("github", "https://github.com/cli/cli/releases/download/v2.40.0/gh_2.40.0_linux_amd64.tar.gz"),
]
BENCH_BYTES = 3 * 1024 * 1024
BENCH_SKIP = 256 * 1024
LIGHT_PROBE_LIMIT = 3 * 1024 * 1024
BENCH_KEEP_TOP = 3
REFRESH_THROTTLE = 600
ALERT_THROTTLE = 3600


def log(*args: Any) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}]", *args, flush=True)


def load_state(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def merge_bench_records(disk_bench: list[dict[str, Any]], mem_bench: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for rec in (disk_bench or []) + (mem_bench or []):
        at = rec.get("at")
        if at:
            merged[at] = rec
    return [merged[k] for k in sorted(merged)][-14:]


def save_state(path: Path, st: dict[str, Any], lock: threading.Lock | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")

    def _serialize() -> str:
        disk_bench: list[dict[str, Any]] = []
        if path.is_file():
            try:
                disk_bench = json.loads(path.read_text(encoding="utf-8")).get("bench") or []
            except Exception:
                pass
        merged = merge_bench_records(disk_bench, st.get("bench") or [])
        if merged:
            st["bench"] = merged
        return json.dumps(st, ensure_ascii=False, indent=2)

    if lock:
        with lock:
            payload = _serialize()
    else:
        payload = _serialize()
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def quota_map_from_config(cfg: HubConfig) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for q in cfg.providers_raw.get("quota_pool") or []:
        qkey = q["id"].upper()
        out[f"{qkey}主力"] = {
            "provider": q["id"],
            "label": q.get("label", qkey),
            "pref": f"{qkey}优选",
            "auto": f"{qkey}自动",
            "prefix": q.get("prefix", ""),
            "bench_filter": q.get("bench_filter", "新加坡"),
        }
    return out


def strip_prefix(name: str, prefix: str) -> str:
    if prefix and name.startswith(prefix):
        return name[len(prefix):]
    return name


def active_quota_info(cfg: HubConfig, api: MihomoClient) -> tuple[str | None, dict[str, Any] | None]:
    qmap = quota_map_from_config(cfg)
    if not qmap:
        return None, None
    cur = api.group_now(QUOTA_MAIN_GROUP)
    if cur in qmap:
        return cur, qmap[cur]
    first_key = next(iter(qmap))
    return first_key, qmap[first_key]


def _probe_one(url: str, ok_codes: tuple[int, ...], via: str, timeout: int = 8) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": via, "https": via}))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
            "Accept": "*/*",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status in ok_codes
    except urllib.error.HTTPError as e:
        return e.code in ok_codes
    except Exception:
        return False


def probe(cfg: HubConfig, via: str | None = None, timeout: int = 8) -> bool:
    proxy_via = via or f"http://{cfg.socks_user}:{cfg.socks_password}@{cfg.nas_lan_ip}:{cfg.mixed_port}"
    return any(_probe_one(url, codes, proxy_via, timeout=timeout) for url, codes in PROBE_URLS)


def bench_via_url(cfg: HubConfig) -> str:
    return f"http://{cfg.socks_user}:{cfg.socks_password}@127.0.0.1:{cfg.bench_port}"


def download_mbps(url: str, via: str, limit: int = BENCH_BYTES, timeout: int = 20, skip: int = BENCH_SKIP) -> float:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": via, "https": via}))
    t0 = time.time()
    got = 0
    t_steady: float | None = None
    got_steady = 0
    try:
        with opener.open(url, timeout=timeout) as r:
            while got < limit:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if t_steady is None and got >= skip:
                    t_steady = time.time()
                    got_steady = 0
                elif t_steady is not None:
                    got_steady += len(chunk)
                if time.time() - t0 > timeout:
                    break
    except Exception:
        pass
    if t_steady is None or got_steady < 256 * 1024:
        return 0.0
    dt = time.time() - t_steady
    return (got_steady / dt / 1048576) if dt > 0 else 0.0


def fetch_sub_info(url: str, timeout: int = 25) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "clash-verge/v2.5.10"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            hdr = r.headers.get("subscription-userinfo", "")
    except Exception as e:
        return {"error": str(e)[:80]}
    if not hdr:
        return {"error": "无 subscription-userinfo 头"}
    info: dict[str, Any] = {}
    for part in hdr.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                info[k.strip()] = int(v.strip())
            except ValueError:
                info[k.strip()] = v.strip()
    used = info.get("upload", 0) + info.get("download", 0)
    total = info.get("total") or 0
    gb = 1024 ** 3
    out: dict[str, Any] = {
        "used_gb": round(used / gb, 2),
        "total_gb": round(total / gb, 1) if total else None,
        "_upload": info.get("upload", 0),
        "_download": info.get("download", 0),
        "_total": total,
        "_expire": info.get("expire"),
    }
    if total:
        out["remain_gb"] = round((total - used) / gb, 2)
        out["percent"] = round(used / total * 100, 1)
    if info.get("expire"):
        out["expire"] = datetime.fromtimestamp(int(info["expire"])).strftime("%Y-%m-%d")
    return out


def build_board_labels(cfg: HubConfig, st: dict[str, Any], usage_map: dict[str, dict[str, Any]], active_prov: str | None) -> list[str]:
    t = st.get("traffic") or {}
    today_str = datetime.now().strftime("%Y-%m-%d")
    gb = 1024 ** 3
    today = (t.get("today", 0) if t.get("date") == today_str else 0) / gb
    month = t.get("month_bytes", 0) / gb
    labels = [f"{INFO_MARK} 今日 {today:.2f}G｜本月 {month:.2f}G"]

    devs = t.get("devices") or {}
    short_map = {"Windows": "Win"}
    parts: list[str] = []
    for name, v in sorted(devs.items(), key=lambda x: -(x[1].get("today") or 0)):
        if v.get("date") != today_str:
            continue
        d = (v.get("today") or 0) / gb
        if d >= 0.01:
            parts.append(f"{short_map.get(name, name)} {d:.2f}G")
        if len(parts) >= 3:
            break
    if parts:
        labels.append(f"{INFO_MARK} 设备 " + " / ".join(parts))

    for q in cfg.providers_raw.get("quota_pool") or []:
        u = usage_map.get(q["id"]) or {}
        lbl = q.get("label", q["id"])
        if u.get("error") or u.get("remain_gb") is None:
            labels.append(f"{INFO_MARK} {lbl} 获取失败")
        else:
            role = "(主)" if q["id"] == active_prov else "(备)"
            labels.append(f"{INFO_MARK} {lbl}{role} 剩{u['remain_gb']:.0f}G/{u['total_gb']:.0f}G")

    for b in cfg.providers_raw.get("backups") or []:
        u = usage_map.get(b["id"]) or {}
        lbl = b.get("label", b["id"])
        if u.get("error") or u.get("remain_gb") is None:
            labels.append(f"{INFO_MARK} {lbl} 无用量头")
        else:
            tag = "(共用)" if b.get("shared") else ""
            labels.append(f"{INFO_MARK} {lbl}{tag} 剩{u['remain_gb']:.0f}G/{u['total_gb']:.0f}G")

    return labels


def sync_usage(cfg: HubConfig, api: MihomoClient, st: dict[str, Any], st_lock: threading.Lock) -> list[str]:
    usage_map: dict[str, dict[str, Any]] = {}
    head_items: list[dict[str, Any]] = []

    for q in cfg.providers_raw.get("quota_pool") or []:
        u = fetch_sub_info(q["url"])
        usage_map[q["id"]] = u
        if not q.get("shared"):
            head_items.append(u)
    for b in cfg.providers_raw.get("backups") or []:
        u = fetch_sub_info(b["url"])
        usage_map[b["id"]] = u
        if not b.get("shared"):
            head_items.append(u)

    _, active_info = active_quota_info(cfg, api)
    active_prov = active_info["provider"] if active_info else None
    with st_lock:
        st_snapshot = json.loads(json.dumps(st))
    labels = build_board_labels(cfg, st_snapshot, usage_map, active_prov)

    # Write subscription-userinfo header
    up = sum(x.get("_upload") or 0 for x in head_items if isinstance(x.get("_upload"), int))
    dn = sum(x.get("_download") or 0 for x in head_items if isinstance(x.get("_download"), int))
    tt = sum(x.get("_total") or 0 for x in head_items if isinstance(x.get("_total"), int))
    ex = min((x.get("_expire") for x in head_items if isinstance(x.get("_expire"), int)), default=0)
    if tt:
        cfg.usage_head_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.usage_head_path.write_text(
            json.dumps({"userinfo": f"upload={up}; download={dn}; total={tt}; expire={ex}", "interval": 1}, ensure_ascii=False),
            encoding="utf-8",
        )

    # Sync into client profiles (append 📊 fake nodes at end + isolated BOARD_GROUP)
    fake_nodes = [
        {"name": lbl, "type": "ss", "server": "127.0.0.1", "port": 1, "cipher": "aes-128-gcm", "password": "x", "udp": False}
        for lbl in labels
    ]
    for kind in ("nas", "nas-ios", "nas-gaming"):
        p = cfg.profiles_dir / f"{kind}.yaml"
        if not p.is_file():
            continue
        d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        real_proxies = [x for x in (d.get("proxies") or []) if not str(x.get("name", "")).startswith(INFO_MARK)]
        d["proxies"] = real_proxies + fake_nodes
        groups = []
        for g in d.get("proxy-groups") or []:
            if g.get("name") == BOARD_GROUP:
                continue
            g["proxies"] = [x for x in (g.get("proxies") or []) if not str(x).startswith(INFO_MARK)]
            groups.append(g)
        groups.append({"name": BOARD_GROUP, "type": "select", "proxies": list(labels)})
        d["proxy-groups"] = groups
        p.write_text(yaml.dump(d, allow_unicode=True, sort_keys=False, default_flow_style=False), encoding="utf-8")

    cfg.usage_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.usage_path.write_text(
        json.dumps({"providers": usage_map, "active_pool": active_prov, "labels": labels}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return labels


def check_quota(cfg: HubConfig, api: MihomoClient, usage_data: dict[str, Any] | None = None) -> str | None:
    """Rotate main quota pool group to the highest-remaining quota account when below threshold."""
    qmap = quota_map_from_config(cfg)
    if len(qmap) < 2:
        return None
    cur_key, cur_info = active_quota_info(cfg, api)
    if not cur_key or not cur_info:
        return None
    if usage_data is None:
        try:
            usage_data = json.loads(cfg.usage_path.read_text(encoding="utf-8")).get("providers") or {}
        except Exception:
            return None
    infos = {info["provider"]: (usage_data.get(info["provider"]) or {}) for info in qmap.values()}
    ci = infos.get(cur_info["provider"]) or {}
    remain, total = ci.get("remain_gb"), ci.get("total_gb")
    if remain is None or not total:
        return None
    need = max(cfg.quota_min_gb, total * cfg.quota_min_ratio)
    if remain >= need:
        return None
    best_p, best_i = max(infos.items(), key=lambda kv: kv[1].get("remain_gb") or 0)
    best_remain = best_i.get("remain_gb") or 0
    if best_p == cur_info["provider"] or best_remain <= remain:
        return None
    target = next(k for k, v in qmap.items() if v["provider"] == best_p)
    api.set_group(QUOTA_MAIN_GROUP, target)
    log(f"额度轮换：{cur_key}（剩 {remain}G）→ {target}（剩 {best_remain}G）")
    send_notifications(
        cfg,
        "机场额度轮换",
        f"当前账号剩余 {remain} G 低于阈值 {need:.0f} G\n已切换到 {target}（剩 {best_remain} G）",
    )
    return target


def mirror_winner_to_other_groups(cfg: HubConfig, api: MihomoClient, active_key: str, winner_base_name: str) -> None:
    qmap = quota_map_from_config(cfg)
    for key, info in qmap.items():
        if key == active_key:
            continue
        target_name = info["prefix"] + winner_base_name
        try:
            nodes = [n["name"] for n in api.provider_nodes(info["provider"])]
            if target_name in nodes:
                api.set_group(info["pref"], target_name)
                log(f"[{info['provider']}] 同步镜像最优节点 → {target_name}")
        except Exception as e:
            log(f"[{info['provider']}] 镜像节点失败:", str(e)[:100])


def _baseline(cfg: HubConfig, st: dict[str, Any], prov: str, node_name: str) -> float | None:
    qmap = quota_map_from_config(cfg)
    prefix = next((v["prefix"] for v in qmap.values() if v["provider"] == prov), "")
    base_name = strip_prefix(node_name, prefix)
    for rec in reversed(st.get("bench", [])):
        by_p = rec.get("by_provider") or {}
        pools = ([by_p[prov]] if prov in by_p else []) + list(by_p.values()) + [rec.get("results") or []]
        for pool in pools:
            for r in pool:
                rn = r.get("name", "")
                r_base = r.get("base_name") or rn
                if rn == node_name or r_base == base_name:
                    val = (r.get("per_target") or {}).get("google") or r.get("mbps")
                    if val and val > 0:
                        return float(val)
    return None


def light_probe(cfg: HubConfig, api: MihomoClient, st: dict[str, Any], st_lock: threading.Lock) -> None:
    key, info = active_quota_info(cfg, api)
    if not key or not info:
        return
    prov, pref = info["provider"], info["pref"]
    cur = api.group_now(pref)
    if not cur:
        return
    try:
        api.set_group(BENCH_GROUP, cur)
        time.sleep(0.4)
    except Exception as e:
        log(f"对齐测速组失败({prov}):", str(e)[:80])
        return

    via = bench_via_url(cfg)
    mbps = download_mbps(BENCH_TARGETS[0][1], via, limit=LIGHT_PROBE_LIMIT, timeout=20)
    if mbps <= 0.2:
        time.sleep(0.6)
        mbps = download_mbps(BENCH_TARGETS[0][1], via, limit=LIGHT_PROBE_LIMIT, timeout=20)
    if mbps <= 0.2:
        mbps = download_mbps(BENCH_TARGETS[1][1], via, limit=LIGHT_PROBE_LIMIT, timeout=20)

    with st_lock:
        base = _baseline(cfg, st, prov, cur)
        low = bool(base and mbps > 0 and mbps < base * cfg.light_probe_ratio)
        st.setdefault("light_probe", {})[prov] = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "group": key,
            "node": cur,
            "mbps": round(mbps, 2),
            "baseline": base,
        }
        st["low_probes"] = (st.get("low_probes", 0) + 1) if low else 0
        lp_cnt = st["low_probes"]
        should_alert = False
        if low and lp_cnt >= 2:
            st["bench_request"] = True
            if time.time() - st.get("last_degrade_alert", 0) > 86400:
                st["last_degrade_alert"] = time.time()
                should_alert = True

    if low:
        log(f"轻量探测[{prov}]: {cur} {mbps:.2f} MB/s < 基准 {base} 的 {int(cfg.light_probe_ratio*100)}%（连续 {lp_cnt} 次）")
    else:
        log(f"轻量探测[{prov}]: {cur} {mbps:.2f} MB/s（基准 {base}）")

    if should_alert:
        send_notifications(cfg, "节点吞吐退化", f"当前主出口节点 {cur} 吞吐连续 {lp_cnt} 次低于基准，已触发补测。")
    save_state(cfg.state_path, st, st_lock)


def run_bench(cfg: HubConfig, api: MihomoClient, st: dict[str, Any], st_lock: threading.Lock) -> None:
    active_key, active_info = active_quota_info(cfg, api)
    if not active_key or not active_info:
        return
    prov, pref, prefix = active_info["provider"], active_info["pref"], active_info["prefix"]
    bfilter = active_info["bench_filter"]

    try:
        api.healthcheck_provider(prov, PROBE_URLS[0][0])
    except Exception as e:
        log(f"healthcheck[{prov}] 失败:", e)

    nodes = api.provider_nodes(prov)
    cand = [n for n in nodes if bfilter in n["name"] and n["delay"] > 0]
    if not cand:
        cand = [n for n in nodes if bfilter in n["name"]]
    if not cand:
        log(f"测速[{prov}]：没有匹配 {bfilter} 的候选节点")
        return

    via = bench_via_url(cfg)
    results = []
    for n in cand:
        try:
            api.set_group(BENCH_GROUP, n["name"])
        except Exception:
            continue
        time.sleep(0.4)
        per = {}
        for tname, url in BENCH_TARGETS:
            mbps = download_mbps(url, via, limit=BENCH_BYTES, timeout=20)
            if mbps <= 0.2:
                time.sleep(0.6)
                mbps = download_mbps(url, via, limit=BENCH_BYTES, timeout=20)
            per[tname] = round(mbps, 2)
        vals = [v for v in per.values() if v > 0.2]
        score = (sum(vals) / len(vals)) if vals else 0.0
        if len(vals) == 1:
            score *= 0.7
        results.append({
            "name": n["name"],
            "base_name": strip_prefix(n["name"], prefix),
            "mbps": round(score, 2),
            "delay": n["delay"],
            "per_target": per,
        })
        log(f"测速[{prov}] {n['name']} → 综合 {score:.2f} MB/s（google {per.get('google')} / github {per.get('github')}）")

    results.sort(key=lambda x: -x["mbps"])
    good = [r for r in results if r["mbps"] > 0][:BENCH_KEEP_TOP]
    if not good:
        log(f"测速[{prov}]：全部失败")
        return

    top = good[0]
    cur = api.group_now(pref)
    cur_mbps = next((r["mbps"] for r in results if r["name"] == cur), 0)
    if cur != top["name"] and (cur_mbps <= 0 or top["mbps"] > cur_mbps * 1.2):
        api.set_group(pref, top["name"])
        log(f"[{prov}] 切换到最快节点：{top['name']}（{top['mbps']} MB/s）")
        send_notifications(cfg, f"测速切换：{prov}", f"新节点：{top['name']}\n吞吐：{top['mbps']} MB/s\n原节点：{cur}（{cur_mbps} MB/s）")
        mirror_winner_to_other_groups(cfg, api, active_key, top["base_name"])
    else:
        log(f"[{prov}] 保持 {cur}（{cur_mbps} MB/s），最优 {top['name']}（{top['mbps']} MB/s）")

    with st_lock:
        st.setdefault("bench", [])
        st["bench"].append({
            "at": datetime.now().isoformat(timespec="seconds"),
            "active_group": active_key,
            "provider": prov,
            "results": results,
            "by_provider": {prov: results},
        })
        st["bench"] = st["bench"][-14:]


def run_selftest(cfg: HubConfig, api: MihomoClient) -> int:
    ok = True

    def chk(name: str, fn) -> None:
        nonlocal ok
        try:
            v = fn()
            log(f"  [{'OK' if v else 'FAIL'}] {name}: {v}")
            ok = ok and bool(v)
        except Exception as e:
            log(f"  [FAIL] {name}: {str(e)[:120]}")
            ok = False

    _, info = active_quota_info(cfg, api)
    chk("mihomo API", api.version)
    if info:
        chk(f"活跃 provider ({info['provider']})", lambda: len(api.provider_nodes(info["provider"])))
        chk(QUOTA_MAIN_GROUP, lambda: api.group_now(QUOTA_MAIN_GROUP))
        chk("测速口可达", lambda: probe(cfg, via=bench_via_url(cfg)))
    chk("主出口", lambda: api.group_now("主出口"))
    chk("AI干净出口", lambda: api.group_now("AI干净出口"))
    chk("主入口双探活", lambda: probe(cfg))
    log("自检结果：" + ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


def build_report(cfg: HubConfig, api: MihomoClient, hours: int = 24) -> str:
    st = load_state(cfg.state_path)
    out = [f"# NAS Proxy Hub 运行摘要\n", f"统计窗口：最近 {hours} 小时（生成于 {datetime.now():%Y-%m-%d %H:%M}）\n"]
    out.append("## 一、当前链路\n\n| 对象 | 当前选择 |\n|---|---|")
    for g in ("主出口", QUOTA_MAIN_GROUP, "Google出口", "AI干净出口", "YouTube"):
        val = api.group_now(g)
        if val:
            out.append(f"| {g} | {val} |")
    out.append("")
    hist = st.get("bench") or []
    out.append("## 二、最近一次节点测速\n")
    if hist:
        last = hist[-1]
        out.append(f"时间：{last['at']}（主力 {last.get('active_group', '-')} / {last.get('provider', '-')}）\n")
        for r in sorted(last.get("results") or [], key=lambda x: -x["mbps"])[:5]:
            out.append(f"- `{r['name']}`：**{r['mbps']} MB/s**（google {r['per_target'].get('google')} / github {r['per_target'].get('github')}）")
    else:
        out.append("（暂无测速记录）")
    t = st.get("traffic") or {}
    gb = 1024 ** 3
    out.append("\n## 三、流量统计\n")
    out.append(f"- 今日：{t.get('today', 0)/gb:.2f} G ｜ 本月：{t.get('month_bytes', 0)/gb:.2f} G ｜ 累计：{t.get('all_time', 0)/gb:.2f} G")
    return "\n".join(out)


def _is_active_hour(hour: int, span: tuple[int, int]) -> bool:
    start, end = span
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def run_watchdog_loop(cfg: HubConfig, api: MihomoClient, st: dict[str, Any], st_lock: threading.Lock) -> None:
    slots_str = ", ".join(f"{h:02d}:{m:02d}" for h, m in cfg.bench_slots)
    log(f"看门狗启动：探活间隔 {cfg.probe_interval_seconds}s，测速时段 [{slots_str}]")
    fails = 0
    last_exit = api.group_now("主出口")
    qmap = quota_map_from_config(cfg)

    while True:
        try:
            now = datetime.now()
            now_ts = time.time()
            save_state(cfg.state_path, st, st_lock)

            # Tier check
            cur_exit = api.group_now("主出口")
            if cur_exit == QUOTA_MAIN_GROUP:
                with st_lock:
                    st["tier_down"] = 0
                    was_alerted = bool(st.get("tier_alerted"))
                    if was_alerted:
                        st["tier_alerted"] = False
                if was_alerted:
                    save_state(cfg.state_path, st, st_lock)
                    send_notifications(cfg, "NAS 代理已回主线", f"主出口恢复为 {QUOTA_MAIN_GROUP}（{api.group_now(QUOTA_MAIN_GROUP)}）")
            elif qmap:
                with st_lock:
                    st["tier_down"] = st.get("tier_down", 0) + 1
                    td = st["tier_down"]
                    can_tier_alert = td >= 2 and not st.get("tier_alerted") and (now_ts - st.get("last_tier_alert", 0) > 21600)
                    if can_tier_alert:
                        st["tier_alerted"] = True
                        st["last_tier_alert"] = now_ts
                if can_tier_alert:
                    save_state(cfg.state_path, st, st_lock)
                    send_notifications(cfg, "主流量池已降级", f"当前主出口已切到 {cur_exit}，属于节点/线路级故障。")

            check_quota(cfg, api)

            with st_lock:
                due_usage = now_ts - st.get("last_usage_sync", 0) > 1800
                if due_usage:
                    st["last_usage_sync"] = now_ts
            if due_usage:
                save_state(cfg.state_path, st, st_lock)
                sync_usage(cfg, api, st, st_lock)

            with st_lock:
                due_lp = _is_active_hour(now.hour, cfg.active_hours) and (now_ts - st.get("last_light_probe", 0) > cfg.light_probe_interval)
                if due_lp:
                    st["last_light_probe"] = now_ts
            if due_lp:
                save_state(cfg.state_path, st, st_lock)
                light_probe(cfg, api, st, st_lock)

            cur_mins = now.hour * 60 + now.minute
            slot_key: str | None = None
            for sh, sm in cfg.bench_slots:
                if 0 <= cur_mins - (sh * 60 + sm) < 30:
                    cand_key = f"{now:%Y-%m-%d}-{sh:02d}{sm:02d}"
                    with st_lock:
                        if st.get("last_bench_slot") != cand_key:
                            slot_key = cand_key
                    break

            with st_lock:
                triggered = bool(st.get("bench_request")) and (now_ts - st.get("last_bench_ts", 0) > 7200)
                if slot_key or triggered:
                    st["bench_request"] = False
                    st["last_bench_ts"] = now_ts
                    if slot_key:
                        st["last_bench_slot"] = slot_key
            if slot_key or triggered:
                save_state(cfg.state_path, st, st_lock)
                run_bench(cfg, api, st, st_lock)
                save_state(cfg.state_path, st, st_lock)

            ok = probe(cfg)
            if not ok:
                time.sleep(1.5)
                ok = probe(cfg)
            if ok:
                if fails:
                    with st_lock:
                        was_down = bool(st.get("alerted_down"))
                        if was_down:
                            st["alerted_down"] = False
                            st["last_recover_alert"] = now_ts
                    if was_down:
                        save_state(cfg.state_path, st, st_lock)
                        send_notifications(cfg, "NAS 代理已恢复", f"主出口恢复可用。\n当前：{api.group_now('主出口')}")
                fails = 0
            else:
                fails += 1
                log(f"主出口探活失败（连续 {fails} 次）")
                _, info = active_quota_info(cfg, api)
                if fails == 2 and info:
                    with st_lock:
                        can_ref = now_ts - st.get("last_refresh", 0) > REFRESH_THROTTLE
                        if can_ref:
                            st["last_refresh"] = now_ts
                    if can_ref:
                        save_state(cfg.state_path, st, st_lock)
                        try:
                            api.refresh_provider(info["provider"])
                        except Exception:
                            pass
                    try:
                        api.healthcheck_provider(info["provider"], PROBE_URLS[0][0])
                    except Exception:
                        pass
                if fails == 3:
                    for qinfo in qmap.values():
                        try:
                            api.refresh_provider(qinfo["provider"])
                        except Exception:
                            pass
                    with st_lock:
                        can_alert = now_ts - st.get("last_down_alert", 0) > ALERT_THROTTLE
                        if can_alert:
                            st["last_down_alert"] = now_ts
                            st["alerted_down"] = True
                    if can_alert:
                        save_state(cfg.state_path, st, st_lock)
                        send_notifications(cfg, "NAS 代理出口异常", f"主出口连续 {fails} 次探活失败，当前：{api.group_now('主出口')}")

            if cur_exit != last_exit:
                log(f"主出口变化：{last_exit} → {cur_exit}")
                last_exit = cur_exit

            time.sleep(cfg.probe_interval_seconds)
        except KeyboardInterrupt:
            return
        except Exception as e:
            log("循环异常:", str(e)[:200])
            time.sleep(30)
