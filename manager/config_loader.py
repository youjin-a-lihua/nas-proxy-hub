"""Configuration loader for .env and config/providers.yaml."""
from __future__ import annotations

import base64
import json
import os
import secrets
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from a .env file without mutating os.environ."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        env[k] = v
    return env


def _read_or_create_secret(path: Path, generator) -> str:
    if path.is_file():
        val = path.read_text(encoding="utf-8").strip()
        if val:
            return val
    path.parent.mkdir(parents=True, exist_ok=True)
    val = generator()
    path.write_text(val + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return val


def _parse_bool(val: str, default: bool = False) -> bool:
    if not val:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_slots(val: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for part in (val or "").split(","):
        part = part.strip()
        if ":" not in part:
            continue
        h, m = part.split(":", 1)
        out.append((int(h), int(m)))
    return out or [(12, 30), (20, 30)]


def _parse_hours(val: str) -> tuple[int, int]:
    parts = (val or "8-1").split("-", 1)
    if len(parts) == 2:
        return int(parts[0]), int(parts[1])
    return 8, 1


@dataclass
class HubConfig:
    root: Path
    runtime_dir: Path
    rules_dir: Path
    providers_path: Path

    tz: str
    nas_lan_ip: str
    lan_cidr: str
    mixed_port: int
    bench_port: int
    sub_port: int
    ui_port: int
    mihomo_api_port: int
    mihomo_api_secret: str

    remote_enabled: bool
    remote_domain: str
    remote_port: int
    remote_ss_key: str

    socks_user: str
    socks_password: str

    probe_interval_seconds: int
    bench_slots: list[tuple[int, int]]
    active_hours: tuple[int, int]
    light_probe_interval: int
    light_probe_ratio: float
    quota_min_gb: float
    quota_min_ratio: float

    alert_threshold_mbps: float
    alert_hold_seconds: int
    alert_window_seconds: int
    alert_cooldown_seconds: int

    smtp_enabled: bool
    smtp_host: str
    smtp_port: int
    smtp_ssl: bool
    smtp_user: str
    smtp_password: str
    smtp_from: str
    smtp_to: list[str]

    serverchan_enabled: bool
    serverchan_sendkey: str

    devices: dict[str, str] = field(default_factory=dict)
    providers_raw: dict[str, Any] = field(default_factory=dict)

    @property
    def mihomo_api_url(self) -> str:
        return f"http://127.0.0.1:{self.mihomo_api_port}"

    @property
    def state_path(self) -> Path:
        return self.runtime_dir / "state" / "state.json"

    @property
    def usage_path(self) -> Path:
        return self.runtime_dir / "state" / "usage.json"

    @property
    def usage_head_path(self) -> Path:
        return self.runtime_dir / "state" / "usage_head.json"

    @property
    def profiles_dir(self) -> Path:
        return self.runtime_dir / "profiles"

    @property
    def mihomo_config_path(self) -> Path:
        return self.runtime_dir / "mihomo" / "config.yaml"

    @property
    def ui_dir(self) -> Path:
        return self.runtime_dir / "ui"


def load_config(
    root: Path | None = None,
    env_file: Path | None = None,
    providers_file: Path | None = None,
    runtime_dir: Path | None = None,
) -> HubConfig:
    """Load HubConfig from .env / environment and providers.yaml."""
    hub_root = (root or Path(os.environ.get("HUB_ROOT", "")) or Path(__file__).resolve().parent.parent).resolve()
    env_path = env_file or (hub_root / ".env")
    file_env = parse_env_file(env_path)

    def get(key: str, default: str = "") -> str:
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        return file_env.get(key, default)

    rt_dir = (runtime_dir or (hub_root / "runtime")).resolve()
    secrets_dir = rt_dir / "secrets"

    socks_pw = get("SOCKS_PASSWORD") or _read_or_create_secret(
        secrets_dir / "socks.key",
        lambda: "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16)),
    )
    ss_key = get("REMOTE_SS_KEY") or _read_or_create_secret(
        secrets_dir / "remote_ss.key",
        lambda: base64.b64encode(os.urandom(16)).decode(),
    )

    prov_path = providers_file or (hub_root / "config" / "providers.yaml")
    if not prov_path.is_file():
        raise FileNotFoundError(f"Providers file not found: {prov_path}")
    providers_raw = yaml.safe_load(prov_path.read_text(encoding="utf-8")) or {}

    try:
        devices = json.loads(get("DEVICES_JSON", "{}"))
    except json.JSONDecodeError:
        devices = {}

    smtp_to_raw = get("SMTP_TO", "")
    smtp_to = [x.strip() for x in smtp_to_raw.split(",") if x.strip()]

    return HubConfig(
        root=hub_root,
        runtime_dir=rt_dir,
        rules_dir=hub_root / "rules",
        providers_path=prov_path,
        tz=get("TZ", "Asia/Shanghai"),
        nas_lan_ip=get("NAS_LAN_IP", "192.168.1.88"),
        lan_cidr=get("LAN_CIDR", "192.168.1.0/24"),
        mixed_port=int(get("MIXED_PORT", "7890")),
        bench_port=int(get("BENCH_PORT", "7894")),
        sub_port=int(get("SUB_PORT", "7881")),
        ui_port=int(get("UI_PORT", "7882")),
        mihomo_api_port=int(get("MIHOMO_API_PORT", "9090")),
        mihomo_api_secret=get("MIHOMO_API_SECRET", ""),
        remote_enabled=_parse_bool(get("REMOTE_ENABLED", "true"), True),
        remote_domain=get("REMOTE_DOMAIN", "nas.example.com"),
        remote_port=int(get("REMOTE_PORT", "47900")),
        remote_ss_key=ss_key,
        socks_user=get("SOCKS_USER", "home"),
        socks_password=socks_pw,
        probe_interval_seconds=int(get("PROBE_INTERVAL_SECONDS", "90")),
        bench_slots=_parse_slots(get("BENCH_SLOTS", "12:30,20:30")),
        active_hours=_parse_hours(get("ACTIVE_HOURS", "8-1")),
        light_probe_interval=int(get("LIGHT_PROBE_INTERVAL", "3600")),
        light_probe_ratio=float(get("LIGHT_PROBE_RATIO", "0.30")),
        quota_min_gb=float(get("QUOTA_MIN_GB", "20")),
        quota_min_ratio=float(get("QUOTA_MIN_RATIO", "0.10")),
        alert_threshold_mbps=float(get("ALERT_THRESHOLD_MBPS", "20")),
        alert_hold_seconds=int(get("ALERT_HOLD_SECONDS", "5")),
        alert_window_seconds=int(get("ALERT_WINDOW_SECONDS", "10")),
        alert_cooldown_seconds=int(get("ALERT_COOLDOWN_SECONDS", "300")),
        smtp_enabled=_parse_bool(get("SMTP_ENABLED", "false"), False),
        smtp_host=get("SMTP_HOST", "smtp.qq.com"),
        smtp_port=int(get("SMTP_PORT", "465")),
        smtp_ssl=_parse_bool(get("SMTP_SSL", "true"), True),
        smtp_user=get("SMTP_USER", ""),
        smtp_password=get("SMTP_PASSWORD", ""),
        smtp_from=get("SMTP_FROM", ""),
        smtp_to=smtp_to,
        serverchan_enabled=_parse_bool(get("SERVERCHAN_ENABLED", "false"), False),
        serverchan_sendkey=get("SERVERCHAN_SENDKEY", ""),
        devices=devices,
        providers_raw=providers_raw,
    )
