"""Render Mihomo core config, client profiles, and UI nginx/config.js."""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

import yaml

from manager.config_loader import HubConfig

INFO_MARK = "📊"
BOARD_GROUP = "📊 状态看板"
DEFAULT_BOARD_LABEL = f"{INFO_MARK} 等待首次同步用量"
QUOTA_MAIN_GROUP = "主流量池"
BENCH_GROUP = "测速入口"
DEFAULT_QUOTA_PORT = 7893
DEFAULT_QUOTA_CLIENT_LABEL = "NAS-主力池"

REMOTE_TOP_ISOLATION = [
    "AND,((IN-NAME,remote-ss),(IP-CIDR,192.168.0.0/16,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,10.0.0.0/8,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,172.16.0.0/12,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,127.0.0.0/8,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,100.64.0.0/10,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR6,::1/128,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR6,fc00::/7,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR6,fe80::/10,no-resolve)),REJECT",
    "AND,((IN-NAME,remote-ss),(DOMAIN-SUFFIX,local)),REJECT",
    "AND,((IN-NAME,remote-ss),(DOMAIN-SUFFIX,lan)),REJECT",
]

REMOTE_REBIND_ISOLATION = [
    "AND,((IN-NAME,remote-ss),(IP-CIDR,192.168.0.0/16)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,10.0.0.0/8)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,172.16.0.0/12)),REJECT",
    "AND,((IN-NAME,remote-ss),(IP-CIDR,127.0.0.0/8)),REJECT",
]

PRIVATE_BOTTOM_DIRECT = [
    "DOMAIN-SUFFIX,local,DIRECT",
    "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
    "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
    "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
    "IP-CIDR,100.64.0.0/10,DIRECT,no-resolve",
    "IP-CIDR6,::1/128,DIRECT,no-resolve",
    "IP-CIDR6,fc00::/7,DIRECT,no-resolve",
    "IP-CIDR6,fe80::/10,DIRECT,no-resolve",
    "IP-CIDR6,fd00::/8,DIRECT,no-resolve",
]


def _load_rule_bundle(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def deduplicate_rules(rules: list[str]) -> list[str]:
    """Keep first active rule and drop exact duplicates or shadowed domain/suffix/keyword rules."""
    seen_exact: set[str] = set()
    seen_domains: set[str] = set()
    seen_suffixes: set[str] = set()
    seen_keywords: list[str] = []
    out: list[str] = []

    for r in rules:
        parts = r.split(",")
        rtype = parts[0]
        if rtype in ("AND", "MATCH"):
            out.append(r)
            continue
        if r in seen_exact:
            continue
        if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
            vlow = parts[1].lower()
            if rtype == "DOMAIN" and vlow in seen_domains:
                continue
            labels = vlow.split(".")
            shadowed = any(".".join(labels[i:]) in seen_suffixes for i in range(len(labels)))
            if not shadowed:
                shadowed = any(kw in vlow for kw in seen_keywords)
            if shadowed:
                continue
            seen_exact.add(r)
            if rtype == "DOMAIN":
                seen_domains.add(vlow)
            else:
                seen_suffixes.add(vlow)
            out.append(r)
        elif rtype == "DOMAIN-KEYWORD":
            vlow = parts[1].lower()
            if any(kw in vlow for kw in seen_keywords):
                continue
            seen_exact.add(r)
            seen_keywords.append(vlow)
            out.append(r)
        else:
            seen_exact.add(r)
            out.append(r)
    return out


def _build_proxy_providers(cfg: HubConfig) -> tuple[dict[str, Any], list[str]]:
    raw = cfg.providers_raw
    providers: dict[str, Any] = {}
    provider_hosts: list[str] = []
    seen_hosts: set[str] = set()

    def add_prov(pid: str, url: str, prefix: str = "", exclude: str = "", lazy: bool = False):
        if not url:
            return
        entry: dict[str, Any] = {
            "type": "http",
            "url": url,
            "interval": 3600,
            "path": f"/root/.config/mihomo/providers/{pid}.yaml",
            "proxy": "DIRECT",
            "header": {"User-Agent": ["clash-verge/v2.5.10"]},
            "health-check": {
                "enable": True,
                "url": "https://cp.cloudflare.com/generate_204",
                "interval": 900,
            },
        }
        if lazy:
            entry["health-check"]["lazy"] = True
        if exclude:
            entry["exclude-filter"] = exclude
        if prefix:
            entry["override"] = {"additional-prefix": prefix}
        providers[pid] = entry
        host = urllib.parse.urlparse(url).hostname
        if host and host not in seen_hosts:
            seen_hosts.add(host)
            provider_hosts.append(host)

    for idx, q in enumerate(raw.get("quota_pool") or []):
        add_prov(
            q["id"],
            q["url"],
            prefix=q.get("prefix", ""),
            exclude=q.get("exclude_filter", "(剩余流量|距离下次重置|套餐到期)"),
            lazy=(idx > 0),
        )
    for b in raw.get("backups") or []:
        add_prov(b["id"], b["url"], exclude=b.get("exclude_filter", "(官网|MITM|BETA|剩余流量|套餐到期)"))
    clean = raw.get("clean_ai") or {}
    if clean.get("id") and clean.get("url"):
        add_prov(clean["id"], clean["url"], exclude=clean.get("exclude_filter", "(剩余流量|距离下次重置|套餐到期)"))

    return providers, provider_hosts


def build_mihomo_config(cfg: HubConfig) -> dict[str, Any]:
    """Generate complete Mihomo config dict."""
    raw = cfg.providers_raw
    quota_pool = raw.get("quota_pool") or []
    backups = raw.get("backups") or []
    clean = raw.get("clean_ai") or {}
    extra_listeners = raw.get("extra_listeners") or []

    providers, provider_hosts = _build_proxy_providers(cfg)

    # Listeners
    listeners: list[dict[str, Any]] = []
    if clean.get("port") and clean.get("label"):
        listeners.append({
            "name": "clean_ai",
            "type": "socks",
            "listen": cfg.nas_lan_ip,
            "port": int(clean["port"]),
            "proxy": f"{clean['label']}自选",
            "udp": True,
        })
    for idx, b in enumerate(backups, 1):
        if b.get("port"):
            listeners.append({
                "name": f"backup_{idx}",
                "type": "socks",
                "listen": cfg.nas_lan_ip,
                "port": int(b["port"]),
                "proxy": f"{b['label']}自选",
                "udp": True,
            })
    if quota_pool:
        quota_port = int(raw.get("quota_pool_port", DEFAULT_QUOTA_PORT))
        listeners.append({
            "name": "quota_main",
            "type": "socks",
            "listen": cfg.nas_lan_ip,
            "port": quota_port,
            "proxy": QUOTA_MAIN_GROUP,
            "udp": True,
        })
        listeners.append({
            "name": "bench",
            "type": "mixed",
            "listen": "127.0.0.1",
            "port": cfg.bench_port,
            "proxy": BENCH_GROUP,
            "users": [{"username": cfg.socks_user, "password": cfg.socks_password}],
            "udp": False,
        })
    for ex in extra_listeners:
        listeners.append({
            "name": ex["name"],
            "type": "socks",
            "listen": cfg.nas_lan_ip,
            "port": int(ex["port"]),
            "proxy": ex["proxy"],
            "udp": True,
        })
    if cfg.remote_enabled:
        listeners.append({
            "name": "remote-ss",
            "type": "shadowsocks",
            "listen": "::",
            "port": cfg.remote_port,
            "cipher": "2022-blake3-aes-128-gcm",
            "password": cfg.remote_ss_key,
            "udp": True,
        })

    # Proxy groups
    groups: list[dict[str, Any]] = []
    clean_id = clean.get("id", "clean")
    clean_label = clean.get("label", "干净出口")
    google_regions = clean.get("google_regions") or [{"name": "HK", "filter": "香港"}]
    ai_regions = clean.get("ai_regions") or [
        {"name": "SG", "filter": "(狮城|新加坡)"},
        {"name": "JP", "filter": "日本"},
        {"name": "US", "filter": "美国"},
    ]
    all_regions = google_regions + ai_regions

    if clean.get("url"):
        groups.append({"name": f"{clean_label}自选", "type": "select", "use": [clean_id]})
        for reg in all_regions:
            rname = reg["name"]
            rfilter = reg.get("filter", rname)
            groups.append({
                "name": f"{rname}自动",
                "type": "url-test",
                "use": [clean_id],
                "filter": rfilter,
                "url": "https://cp.cloudflare.com/generate_204",
                "interval": 180,
                "timeout": 3000,
                "tolerance": 150,
                "lazy": True,
            })
            groups.append({
                "name": rname,
                "type": "select",
                "proxies": [f"{rname}自动"],
                "use": [clean_id],
                "filter": rfilter,
            })
        groups.append({
            "name": clean_label,
            "type": "fallback",
            "url": "https://cp.cloudflare.com/generate_204",
            "interval": 90,
            "proxies": [f"{r['name']}自动" for r in all_regions],
        })

    backup_auto_names: list[str] = []
    for b in backups:
        bid = b["id"]
        blabel = b["label"]
        groups.append({"name": f"{blabel}自选", "type": "select", "use": [bid]})
        auto_g: dict[str, Any] = {
            "name": f"{blabel}自动",
            "type": "url-test",
            "use": [bid],
            "url": "https://cp.cloudflare.com/generate_204",
            "interval": 180,
            "timeout": 3000,
            "tolerance": 150,
        }
        if b.get("exclude_filter"):
            auto_g["exclude-filter"] = b["exclude_filter"]
        groups.append(auto_g)
        backup_auto_names.append(f"{blabel}自动")

    quota_main_names: list[str] = []
    quota_ids: list[str] = []
    bench_filter = "新加坡"
    for q in quota_pool:
        qid = q["id"]
        qkey = qid.upper()
        nfilter = q.get("node_filter", "(新加坡|日本)")
        bench_filter = q.get("bench_filter", bench_filter)
        quota_ids.append(qid)
        groups.append({"name": f"{qkey}优选", "type": "select", "use": [qid], "filter": nfilter})
        groups.append({
            "name": f"{qkey}自动",
            "type": "url-test",
            "use": [qid],
            "filter": nfilter,
            "url": "https://cp.cloudflare.com/generate_204",
            "interval": 90,
            "timeout": 3000,
            "tolerance": 150,
        })
        groups.append({
            "name": f"{qkey}主力",
            "type": "fallback",
            "url": "https://cp.cloudflare.com/generate_204",
            "interval": 60,
            "proxies": [f"{qkey}优选", f"{qkey}自动"],
        })
        quota_main_names.append(f"{qkey}主力")

    if quota_main_names:
        groups.append({"name": QUOTA_MAIN_GROUP, "type": "select", "proxies": quota_main_names})
        groups.append({"name": BENCH_GROUP, "type": "select", "use": quota_ids, "filter": bench_filter})

    main_members: list[str] = []
    if quota_main_names:
        main_members.append(QUOTA_MAIN_GROUP)
    main_members.extend(backup_auto_names)
    if clean.get("url"):
        main_members.append(clean_label)

    groups.append({
        "name": "主出口",
        "type": "fallback",
        "url": "https://cp.cloudflare.com/generate_204",
        "interval": 60,
        "proxies": main_members or ["DIRECT"],
    })

    region_names = [r["name"] for r in all_regions]
    proxies_members = ["主出口"] + ([clean_label] if clean.get("url") else []) + region_names + backup_auto_names
    groups.append({"name": "Proxies", "type": "select", "proxies": proxies_members})

    fb_id = clean.get("fallback_provider")
    fb_label = next((b["label"] for b in backups if b["id"] == fb_id), None)
    fb_auto = f"{fb_label}自动" if fb_label else (backup_auto_names[0] if backup_auto_names else "Proxies")

    google_exit_members = [r["name"] for r in google_regions] + [f"{r['name']}自动" for r in google_regions] + [fb_auto]
    groups.append({
        "name": "Google出口",
        "type": "fallback",
        "url": "https://cp.cloudflare.com/generate_204",
        "interval": 180,
        "proxies": google_exit_members,
    })
    groups.append({
        "name": "Google",
        "type": "select",
        "proxies": ["Google出口"] + [r["name"] for r in google_regions] + ([f"{clean_label}自选"] if clean.get("url") else []) + [fb_auto, "Proxies"] + [r["name"] for r in ai_regions],
    })

    ai_exit_members = [f"{r['name']}自动" for r in ai_regions] + [fb_auto]
    groups.append({
        "name": "AI干净出口",
        "type": "fallback",
        "url": "https://cp.cloudflare.com/generate_204",
        "interval": 180,
        "proxies": ai_exit_members,
    })
    groups.append({
        "name": "OpenAI",
        "type": "select",
        "proxies": ["AI干净出口"] + [r["name"] for r in ai_regions] + [fb_auto, "Proxies"],
    })

    groups.append({"name": "YouTube", "type": "select", "proxies": ["Proxies"] + region_names})
    groups.append({"name": "Apple", "type": "select", "proxies": ["DIRECT", "Proxies"] + region_names})
    groups.append({"name": "Apple Push", "type": "select", "proxies": ["DIRECT", "Proxies"]})
    groups.append({"name": "Microsoft", "type": "select", "proxies": ["DIRECT", "Proxies"] + region_names})
    groups.append({"name": "Bilibili", "type": "select", "proxies": ["DIRECT"] + [r for r in region_names if r in ("HK", "SG")]})
    for svc in ("Steam", "Telegram", "Netflix", "Disney", "Spotify", "PayPal", "Cloudflare"):
        groups.append({"name": svc, "type": "select", "proxies": ["Proxies", "DIRECT"] + region_names})
    groups.append({"name": "Final", "type": "select", "proxies": ["Proxies", "DIRECT"]})

    # Rules
    direct_bundle = _load_rule_bundle(cfg.rules_dir / "direct.yaml")
    ai_bundle = _load_rule_bundle(cfg.rules_dir / "ai_google.yaml")
    common_bundle = _load_rule_bundle(cfg.rules_dir / "proxy_common.yaml")

    assembled_rules: list[str] = []
    if cfg.remote_enabled:
        assembled_rules.extend(REMOTE_TOP_ISOLATION)
    for host in provider_hosts:
        assembled_rules.append(f"DOMAIN,{host},DIRECT")
    assembled_rules.extend(direct_bundle.get("cn_public") or [])
    assembled_rules.extend(ai_bundle.get("clean_ai") or [])
    assembled_rules.extend(direct_bundle.get("google_direct") or [])
    assembled_rules.extend(ai_bundle.get("google_bulk_and_ads") or [])
    assembled_rules.extend(ai_bundle.get("google_core") or [])
    assembled_rules.extend(ai_bundle.get("youtube") or [])
    assembled_rules.extend(direct_bundle.get("apple_direct") or [])
    assembled_rules.extend(direct_bundle.get("windows_direct") or [])
    assembled_rules.extend(direct_bundle.get("games_direct") or [])
    assembled_rules.extend(direct_bundle.get("cn_apps") or [])
    assembled_rules.extend(direct_bundle.get("pt_direct") or [])
    assembled_rules.extend(common_bundle.get("overseas_common") or [])
    assembled_rules.extend(common_bundle.get("telegram") or [])
    assembled_rules.extend(common_bundle.get("streaming_and_pay") or [])
    assembled_rules.extend(common_bundle.get("cloudflare") or [])
    if cfg.remote_enabled:
        assembled_rules.extend(REMOTE_REBIND_ISOLATION)
    assembled_rules.extend(PRIVATE_BOTTOM_DIRECT)
    assembled_rules.extend([
        "DOMAIN-SUFFIX,cn,DIRECT",
        "GEOIP,CN,DIRECT",
        "MATCH,Final",
    ])

    final_rules = deduplicate_rules(assembled_rules)

    config: dict[str, Any] = {
        "port": 0,
        "socks-port": 0,
        "redir-port": 0,
        "mixed-port": cfg.mixed_port,
        "allow-lan": True,
        "bind-address": cfg.nas_lan_ip,
        "lan-allowed-ips": ["0.0.0.0/0", "::/0"] if cfg.remote_enabled else [cfg.lan_cidr],
        "authentication": [f"{cfg.socks_user}:{cfg.socks_password}"],
        "skip-auth-prefixes": ["127.0.0.1/8", "::1/128"],
        "mode": "rule",
        "log-level": "info",
        "external-controller": f"127.0.0.1:{cfg.mihomo_api_port}",
        "unified-delay": True,
        "tcp-concurrent": True,
        "find-process-mode": "off",
        "ipv6": False,
        "geo-auto-update": True,
        "geo-update-interval": 24,
        "sniffer": {
            "enable": True,
            "parse-pure-ip": False,
            "force-dns-mapping": True,
            "override-destination": True,
            "sniff": {
                "TLS": {"ports": [443], "override-destination": True},
                "HTTP": {"ports": [443], "override-destination": True},
            },
        },
        "dns": {
            "enable": True,
            "ipv6": False,
            "listen": "127.0.0.1:1053",
            "use-hosts": True,
            "enhanced-mode": "fake-ip",
            "fake-ip-range": "198.18.0.1/15",
            "default-nameserver": ["223.5.5.5", "119.29.29.29"],
            "nameserver": [
                "https://dns.alidns.com/dns-query",
                "https://doh.pub/dns-query",
                "223.5.5.5",
                "119.29.29.29",
            ],
            "proxy-server-nameserver": [
                "https://dns.alidns.com/dns-query",
                "https://doh.pub/dns-query",
                "223.5.5.5",
                "119.29.29.29",
            ],
        },
        "proxy-providers": providers,
        "listeners": listeners,
        "proxy-groups": groups,
        "rules": final_rules,
    }
    if cfg.mihomo_api_secret:
        config["secret"] = cfg.mihomo_api_secret
    return config


def _client_fake_ip_filter(cfg: HubConfig, is_ios: bool) -> list[str]:
    items: list[str] = []
    if cfg.remote_domain:
        items.append(cfg.remote_domain)
        parts = cfg.remote_domain.split(".")
        if len(parts) >= 2:
            items.append(".".join(parts[-2:]))
    items.extend(["*.gov.cn", "*.edu.cn"])
    if is_ios:
        items.extend([
            "*.apple.com",
            "*.icloud.com",
            "*.mzstatic.com",
            "captive.apple.com",
            "time.apple.com",
            "*.push.apple.com",
            "*.guzzoni.apple.com",
            "*.cdn-apple.com",
        ])
    else:
        items.extend([
            "*.lan",
            "*.local",
            "*.localdomain",
            "localhost.ptlogin2.qq.com",
            "time.*.com",
            "ntp.*.com",
            "+.pool.ntp.org",
            "stun.*.*",
            "stun.*.*.*",
            "*.apple.com",
            "*.icloud.com",
            "*.msftconnecttest.com",
            "*.msftncsi.com",
            "*.steamcontent.com",
            "*.battlenet.com.cn",
            "*.qq.com",
            "*.wechat.com",
        ])
    return items


def build_client_profile(cfg: HubConfig, kind: str, board_labels: list[str] | None = None) -> dict[str, Any]:
    """Generate a client Clash profile ('nas', 'nas-ios', or 'nas-gaming')."""
    is_ios = kind == "nas-ios"
    tun_enable = kind == "nas"
    raw = cfg.providers_raw
    quota_pool = raw.get("quota_pool") or []
    backups = raw.get("backups") or []
    clean = raw.get("clean_ai") or {}
    extra_listeners = raw.get("extra_listeners") or []

    def socks_node(name: str, port: int) -> dict[str, Any]:
        return {
            "name": name,
            "type": "socks5",
            "server": cfg.nas_lan_ip,
            "port": port,
            "username": cfg.socks_user,
            "password": cfg.socks_password,
            "udp": True,
        }

    real_proxies: list[dict[str, Any]] = [socks_node("NAS-规则", cfg.mixed_port)]
    if cfg.remote_enabled:
        real_proxies.append({
            "name": "NAS-远程",
            "type": "ss",
            "server": cfg.remote_domain,
            "port": cfg.remote_port,
            "cipher": "2022-blake3-aes-128-gcm",
            "password": cfg.remote_ss_key,
            "udp": True,
        })
    quota_port = int(raw.get("quota_pool_port", DEFAULT_QUOTA_PORT))
    quota_client_label = raw.get("quota_pool_client_label") or DEFAULT_QUOTA_CLIENT_LABEL
    if quota_pool:
        real_proxies.append(socks_node(quota_client_label, quota_port))
    if clean.get("port"):
        real_proxies.append(socks_node(clean.get("client_label", f"NAS-{clean.get('label', '干净出口')}"), int(clean["port"])))
    for b in backups:
        if b.get("port"):
            real_proxies.append(socks_node(b.get("client_label", f"NAS-{b['label']}"), int(b["port"])))
    for ex in extra_listeners:
        real_proxies.append(socks_node(ex.get("client_label", ex["name"]), int(ex["port"])))

    labels = board_labels or [DEFAULT_BOARD_LABEL]
    fake_nodes = [
        {"name": lbl, "type": "ss", "server": "127.0.0.1", "port": 1, "cipher": "aes-128-gcm", "password": "x", "udp": False}
        for lbl in labels
    ]

    real_names = [p["name"] for p in real_proxies]
    proxy_choices = (["NAS-自动"] if cfg.remote_enabled else []) + real_names + ["DIRECT"]
    groups: list[dict[str, Any]] = [
        {"name": "PROXY", "type": "select", "proxies": proxy_choices},
    ]
    if cfg.remote_enabled:
        groups.append({
            "name": "NAS-自动",
            "type": "fallback",
            "url": "https://cp.cloudflare.com/generate_204",
            "interval": 60,
            "lazy": True,
            "proxies": ["NAS-规则", "NAS-远程"],
        })
    if is_ios:
        apple_choices = ["DIRECT", "NAS-规则"] + [p["name"] for p in real_proxies if p["name"] not in ("NAS-规则", "NAS-远程", quota_client_label)]
        groups.append({"name": "Apple商店", "type": "select", "proxies": apple_choices})
    groups.append({"name": BOARD_GROUP, "type": "select", "proxies": list(labels)})

    rules: list[str] = []
    if cfg.remote_enabled and cfg.remote_domain:
        rules.append(f"DOMAIN,{cfg.remote_domain},DIRECT")
    rules.extend([
        "DOMAIN-SUFFIX,gov.cn,DIRECT",
        "DOMAIN-SUFFIX,edu.cn,DIRECT",
    ])
    if is_ios:
        rules.extend([
            "DOMAIN-SUFFIX,mzstatic.com,Apple商店",
            "DOMAIN-SUFFIX,itunes.apple.com,Apple商店",
            "DOMAIN-SUFFIX,apps.apple.com,Apple商店",
            "DOMAIN-SUFFIX,iosapps.itunes.apple.com,Apple商店",
        ])
    rules.extend([
        "DOMAIN-SUFFIX,apple.com,DIRECT",
        "DOMAIN-SUFFIX,icloud.com,DIRECT",
        "DOMAIN-SUFFIX,icloud-content.com,DIRECT",
        "DOMAIN-SUFFIX,cdn-apple.com,DIRECT",
        "DOMAIN-SUFFIX,aaplimg.com,DIRECT",
        "DOMAIN-SUFFIX,apple-dns.net,DIRECT",
        "IP-CIDR,17.0.0.0/8,DIRECT,no-resolve",
        "DOMAIN-SUFFIX,google.com,PROXY",
        "DOMAIN-SUFFIX,google.com.hk,PROXY",
        "DOMAIN-SUFFIX,googleapis.com,PROXY",
        "DOMAIN-SUFFIX,gstatic.com,PROXY",
        "DOMAIN-SUFFIX,googleusercontent.com,PROXY",
        "DOMAIN-SUFFIX,youtube.com,PROXY",
        "DOMAIN-SUFFIX,youtu.be,PROXY",
        "DOMAIN-SUFFIX,ytimg.com,PROXY",
        "DOMAIN-SUFFIX,googlevideo.com,PROXY",
        "DOMAIN-KEYWORD,google,PROXY",
        "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
        "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
        "DOMAIN-SUFFIX,steamcontent.com,DIRECT",
        "DOMAIN-SUFFIX,steamstatic.com,DIRECT",
        "DOMAIN-SUFFIX,steamcdn-a.akamaihd.net,DIRECT",
        "DOMAIN-SUFFIX,steampowered.com,DIRECT",
        "DOMAIN-SUFFIX,steamcommunity.com,PROXY",
        "DOMAIN-SUFFIX,windowsupdate.com,DIRECT",
        "DOMAIN-SUFFIX,delivery.mp.microsoft.com,DIRECT",
        "DOMAIN-SUFFIX,msftconnecttest.com,DIRECT",
        "DOMAIN-SUFFIX,msftncsi.com,DIRECT",
        "DOMAIN-SUFFIX,epicgames.com,DIRECT",
        "DOMAIN-SUFFIX,battlenet.com.cn,DIRECT",
        "DOMAIN-SUFFIX,riotgames.com,DIRECT",
        "DOMAIN-SUFFIX,ea.com,DIRECT",
        "DOMAIN-SUFFIX,qq.com,DIRECT",
        "DOMAIN-SUFFIX,servicewechat.com,DIRECT",
        "DOMAIN-SUFFIX,wechat.com,DIRECT",
        "DOMAIN-SUFFIX,xiaoheihe.cn,DIRECT",
        "DOMAIN-SUFFIX,xiaoheihe.com,DIRECT",
        "DOMAIN-SUFFIX,heybox.com,DIRECT",
        "DOMAIN-SUFFIX,163.com,DIRECT",
        "DOMAIN-SUFFIX,mihoyo.com,DIRECT",
        "DOMAIN-SUFFIX,alipay.com,DIRECT",
        "DOMAIN-SUFFIX,cn,DIRECT",
        "GEOIP,CN,DIRECT",
        "MATCH,PROXY",
    ])

    doc: dict[str, Any] = {
        "mixed-port": 7890,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "ipv6": True,
        "dns": {
            "enable": True,
            "ipv6": True,
            "enhanced-mode": "fake-ip",
            "fake-ip-range": "198.18.0.1/16",
            "nameserver": ["223.5.5.5", "119.29.29.29"],
            "fake-ip-filter": _client_fake_ip_filter(cfg, is_ios),
        },
    }
    if not is_ios:
        doc["tun"] = {
            "enable": tun_enable,
            "stack": "system",
            "auto-route": True,
            "auto-detect-interface": True,
            "dns-hijack": ["any:53"],
        } if tun_enable else {"enable": False}
    doc["proxies"] = real_proxies + fake_nodes
    doc["proxy-groups"] = groups
    doc["rules"] = deduplicate_rules(rules)
    return doc


def render_ui_files(cfg: HubConfig) -> None:
    cfg.ui_dir.mkdir(parents=True, exist_ok=True)
    nginx_conf = f"""server {{
    listen {cfg.nas_lan_ip}:{cfg.ui_port};
    server_name _;
    root /usr/share/nginx/html;
    index index.html;

    location /api/ {{
        proxy_pass http://127.0.0.1:{cfg.mihomo_api_port}/;
        proxy_http_version 1.1;
        proxy_set_header Host 127.0.0.1:{cfg.mihomo_api_port};
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
        proxy_buffering off;
    }}

    location = /config.js {{
        add_header Cache-Control "no-store";
    }}

    location / {{
        try_files $uri $uri/ /index.html;
    }}
}}
"""
    config_js = f"""window.__METACUBEXD_CONFIG__ = {{
  defaultBackendURL: 'http://{cfg.nas_lan_ip}:{cfg.ui_port}/api',
  githubToken: '',
}}
"""
    (cfg.ui_dir / "default.conf").write_text(nginx_conf, encoding="utf-8")
    (cfg.ui_dir / "config.js").write_text(config_js, encoding="utf-8")


def render_all(cfg: HubConfig) -> dict[str, Path]:
    """Render Mihomo config, all 3 client profiles, and UI files into runtime/."""
    (cfg.runtime_dir / "mihomo" / "data").mkdir(parents=True, exist_ok=True)
    cfg.profiles_dir.mkdir(parents=True, exist_ok=True)
    (cfg.runtime_dir / "state").mkdir(parents=True, exist_ok=True)

    mihomo_doc = build_mihomo_config(cfg)
    cfg.mihomo_config_path.write_text(
        yaml.dump(mihomo_doc, allow_unicode=True, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )

    outputs: dict[str, Path] = {"mihomo": cfg.mihomo_config_path}
    for kind in ("nas", "nas-ios", "nas-gaming"):
        p = cfg.profiles_dir / f"{kind}.yaml"
        doc = build_client_profile(cfg, kind)
        p.write_text(
            yaml.dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
        outputs[kind] = p

    render_ui_files(cfg)
    return outputs
