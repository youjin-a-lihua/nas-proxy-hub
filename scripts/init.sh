#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if ! command -v docker >/dev/null 2>&1; then
  echo "[ERROR] 未检测到 docker，请先安装 Docker。"
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "[ERROR] 未检测到 docker compose 插件，请先安装 Docker Compose v2。"
  exit 1
fi

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[INIT] 已生成 .env（请按实际环境编辑 NAS_LAN_IP / REMOTE_DOMAIN / 通知参数）"
fi

if [ ! -f "config/providers.yaml" ]; then
  cp config/providers.example.yaml config/providers.yaml
  echo "[INIT] 已生成 config/providers.yaml（请填入你的真实订阅链接）"
fi

mkdir -p runtime/mihomo/data runtime/profiles runtime/state runtime/secrets runtime/ui ui/html

if [ ! -f "ui/html/index.html" ]; then
  echo "[INIT] 正在下载 MetaCubeXD 面板静态文件到 ui/html/ ..."
  UI_URL="https://github.com/MetaCubeX/metacubexd/releases/latest/download/compressed-dist.tgz"
  TMP_TGZ="$(mktemp)"
  if curl -fL --connect-timeout 10 -o "$TMP_TGZ" "$UI_URL"; then
    tar -xzf "$TMP_TGZ" -C ui/html
    rm -f "$TMP_TGZ"
    echo "[INIT] MetaCubeXD 下载完成。"
  else
    rm -f "$TMP_TGZ"
    echo "[WARN] 无法联网下载 MetaCubeXD，请手动下载 compressed-dist.tgz 解压到 ui/html/。"
  fi
fi

echo "[INIT] 正在预生成 Mihomo、客户端与面板配置 ..."
docker compose build proxy-manager
docker compose run --rm --no-deps proxy-manager python -m manager.main --render

echo ""
echo "[OK] 初始化与预渲染完成！接下来可执行："
echo "  1. 确认 .env 与 config/providers.yaml 已填好真实参数"
echo "  2. docker compose up -d"
echo "  3. docker exec proxy-manager python -m manager.main --selftest"
