# NAS Proxy Hub

集中式 Mihomo (Clash Meta) 代理网关与多订阅自动编排系统 —— 专为家庭 NAS、多台 PC / Mac 与手机打造的开源一键部署方案。

所有客户端（Clash Verge / Clash Mi）只需挂载轻量配置，**订阅拉取、节点测速、配额主备切换、流量统计、规则分流、异常看门狗与外出无缝直连**全部下沉到 NAS 侧统一托管。

> 本项目仅提供配置生成、规则编排与运维自动化工具，**不包含任何代理节点或订阅服务**。

---

## 目录

- [核心特性](#核心特性)
- [架构与端口规划](#架构与端口规划)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
  - [.env 环境变量](#env-环境变量)
  - [config/providers.yaml 订阅编排](#configprovidersyaml-订阅编排)
- [客户端接入指南](#客户端接入指南)
- [日常运维与 CLI 命令](#日常运维与-cli-命令)
- [从现有 NAS 迁移](#从现有-nas-迁移)
- [常见问题与排查](#常见问题与排查)
- [安全与合规检查清单](#安全与合规检查清单)
- [开源协议](#开源协议)

---

## 核心特性

1. **三容器解耦架构**
   - `proxy-manager`（Python 编排与看门狗容器）：配置渲染、订阅健康探针、活跃时段真实吞吐测速、1 秒粒度真实流量记账、高带宽异常告警、轻量订阅与客户端配置 HTTP 服务。
   - `mihomo`（代理核心容器）：负责全部规则分流、多入站端口监听、本地 SOCKS5 节点转发以及外出 `Shadowsocks 2022` 入站。
   - `nas-ui`（`nginx:1.27-alpine` 托管 MetaCubeXD 静态面板）：本地浏览器可视化管理 Mihomo 节点、规则与实时连接，并将 `/api/` 反向代理至本机 `:9090`。

2. **配额池与节点故障转移分离（双层容灾）**
   - **大流量配额池（`quota_pool`）**：支持同源多账号/多订阅按剩余流量与比例自动选主，当主订阅剩余流量低于 `QUOTA_MIN_GB` 或剩余比例低于 `QUOTA_MIN_RATIO` 时自动切换到剩余最多的账号并镜像优选节点。
   - **干净节点与备用机场（`clean_ai` / `backups`）**：AI / Google 等高风控业务优先走干净机场按地区自动测速分组，并支持跨机场自动 `fallback` 兜底。

3. **活跃时段真实吞吐测速 + 轻探针**
   - **重测速仅在活跃时段触发**：默认在 `BENCH_SLOTS`（`12:30,20:30`）运行真实小文件下载测速，避免凌晨闲时测速误导白天/晚间体验；测速流量通过独立本机回环入站 `127.0.0.1:BENCH_PORT` 走完并从用户流量统计中剔除。
   - **轻探针按固定间隔巡检**：每 `PROBE_INTERVAL_SECONDS`（默认 90 秒）做活跃/备用池可用性探活；轻量吞吐探测仅在 `ACTIVE_HOURS`（默认 `8-1`，即 08:00 至次日 01:00）按 `LIGHT_PROBE_INTERVAL` 执行，避免深夜无效损耗。

4. **1 秒过滤记账与高带宽持续告警**
   - 通过 Mihomo `/connections` 接口每秒采集真实流量增量，自动剔除测速、探针及 `DIRECT`/`REJECT` 流量，并按 `.env` 中 `DEVICES_JSON` 将源 IP 映射为设备名称（如 Windows / Mac / 手机）统计今日与本月用量。
   - 连续 `ALERT_HOLD_SECONDS` 秒（滑动窗 `ALERT_WINDOW_SECONDS` 内）代理下载速率持续超过 `ALERT_THRESHOLD_MBPS`（单位 `MB/s`，默认 `20 MB/s`）且超过冷却时间 `ALERT_COOLDOWN_SECONDS`（默认 `300s`）时，通过 **邮件（SMTP）** 与 **ServerChan** 发送异常高带宽告警。

5. **精细化分流与安全隔离**
   - 内置三组规则文件（`rules/direct.yaml`、`rules/ai_google.yaml`、`rules/proxy_common.yaml`）：国内政府与教育站点/常见直连域名直连、Apple 商店独立策略（iOS 专用）、AI 与 Google 服务走干净出口、主流境外开发与流媒体资源自动代理。
   - 严格内网隔离：`PRIVATE` 网段与 `REMOTE_TOP_ISOLATION` / `REMOTE_REBIND_ISOLATION` 防止公网 `remote-ss` 访问局域网私有地址或本地回环。

6. **在家 / 外出无缝切换（SS-2022 + SOCKS5）**
   - **在家**：客户端通过 `SOCKS5`（`NAS_LAN_IP:7890-7895`）直连 NAS 上的 Mihomo 各功能入站。
   - **外出**：路由器仅需 1 条 IPv4 端口转发到 `REMOTE_PORT`（默认 `47900`），客户端通过 `SS-2022`（`2022-blake3-aes-128-gcm`）加密连回 NAS，自动使用与家中完全一致的分流引擎与干净出口。
   - **独立状态看板**：客户端内将 `📊 状态看板` 独立分组展示今日/本月用量与各机场剩余配额，与 `NAS-自动` 策略分离，避免误选状态节点导致断网。

---

## 架构与端口规划

### 流量与容器拓扑

```mermaid
flowchart LR
    PC["PC / Mac 客户端 (Clash Verge)"] -->|"在家 SOCKS5 (7890-7895)"| MIHOMO["mihomo 容器 (核心代理与分流)"]
    IOS["iPhone 客户端 (Clash Mi)"] -->|"在家 SOCKS5"| MIHOMO
    IOS -->|"外出 SS-2022 (REMOTE_DOMAIN:47900)"| ROUTER["家庭路由器 (单条端口转发)"]
    PC -->|"外出 SS-2022 (REMOTE_DOMAIN:47900)"| ROUTER
    ROUTER -->|"转发至 NAS:47900"| MIHOMO

    PC -.->|"拉取 nas.yaml / nas-gaming.yaml"| SUB["proxy-manager 容器 (:7881 HTTP)"]
    IOS -.->|"拉取 nas-ios.yaml"| SUB
    ADMIN["浏览器"] -->|"管理面板 (:7882)"| UI["nas-ui 容器 (Nginx + MetaCubeXD)"]
    UI -->|"反向代理 /api/ (:9090)"| MIHOMO

    PM["proxy-manager 看门狗与编排"] -->|"渲染配置与状态同步 (:9090)"| MIHOMO
    PM -->|"读取连接增量与同步订阅配额"| MIHOMO
    PM -->|"高带宽 / 异常告警"| NOTIFY["SMTP 邮件 / ServerChan"]

    MIHOMO -->|"AI 与 Google 流量"| CLEAN["干净出口订阅 (clean_ai)"]
    MIHOMO -->|"日常境外流量"| POOL["主流量池 / 备用机场"]
    MIHOMO -->|"国内 / 政府 / 内网"| DIRECT["本地直连 (DIRECT)"]
```

### 容器职责一览

| 容器名称 | 镜像 / 构建方式 | 网络模式 | 核心职责 |
| :--- | :--- | :--- | :--- |
| `proxy-manager` | 本地 `./manager` 构建（Python 3.12） | `host` | 渲染 `mihomo` 与客户端 YAML、运行看门狗/测速/配额同步/1s 记账与告警，并在 `SUB_PORT` 提供客户端配置 HTTP 服务 |
| `mihomo` | `${MIHOMO_IMAGE}`（默认 `ghcr.io/metacubex/mihomo:latest`） | `host` | 加载生成的 `config.yaml`，监听 SOCKS5/Mixed/SS-2022 入站并提供 `127.0.0.1:9090` API |
| `nas-ui` | `nginx:1.27-alpine` | `host` | 托管 `ui/html/` 静态 MetaCubeXD 面板，并将 `/api/` 代理转发至 `127.0.0.1:9090` |

> 三者均使用 `network_mode: host`，以便直接绑定局域网端口、本机回环测速端口并获取客户端真实局域网 IP 进行设备归类。

### 端口规划表

| 端口 | 配置来源 | 监听绑定 | 用途说明 |
| :--- | :--- | :--- | :--- |
| `7890` | `.env` (`MIXED_PORT`) | `NAS_LAN_IP` | 主 Mixed (HTTP + SOCKS5) 入口，走 `PROXY` 规则链（客户端对应 `NAS-规则`） |
| `7891` | `providers.yaml` (`clean_ai.port`) | `NAS_LAN_IP` | 干净 AI / Google 出口 SOCKS5 入口（示例对应 `NAS-干净出口`） |
| `7892` | `providers.yaml` (`backups[].port`) | `NAS_LAN_IP` | 备用机场直达 SOCKS5 入口（示例对应 `NAS-备用1`） |
| `7893` | `providers.yaml` (`quota_pool_port`) | `NAS_LAN_IP` | 主力配额池（`主流量池`）SOCKS5 入口（示例对应 `NAS-主力池`） |
| `7894` | `.env` (`BENCH_PORT`) | `127.0.0.1` | 仅限本机回环的测速专用入口（`测速入口`），流量统计时自动剔除 |
| `7895` | `providers.yaml` (`extra_listeners[].port`) | `NAS_LAN_IP` | 附加直达监听入口（示例对应 `JP自动` -> 客户端 `NAS-日本`） |
| `47900` | `.env` (`REMOTE_PORT`) | `::`（双栈） | 外出远程回连专用 `SS-2022` 端口（需在路由器做 IPv4 转发，仅当 `REMOTE_ENABLED=true` 启用） |
| `7881` | `.env` (`SUB_PORT`) | `NAS_LAN_IP` | `proxy-manager` HTTP 服务：下发 `nas.yaml`、`nas-ios.yaml`、`nas-gaming.yaml` |
| `7882` | `.env` (`UI_PORT`) | `NAS_LAN_IP` | `nas-ui` (MetaCubeXD) Web 管理界面 |
| `9090` | `.env` (`MIHOMO_API_PORT`) | `127.0.0.1` | Mihomo RESTful External Controller API（默认仅本机与 `nas-ui` `/api/` 访问） |

---

## 目录结构

```text
nas-proxy-hub/
├── .github/
│   └── workflows/
│       └── ci.yml               # GitHub Actions 离线编译与单元测试 CI
├── .env.example                 # 环境变量模板（复制为 .env 后修改）
├── .gitignore                   # 忽略 .env、providers.yaml、runtime/ 与 ui/html/
├── docker-compose.yml           # proxy-manager / mihomo / nas-ui 三容器编排
├── LICENSE                      # MIT 开源协议
├── README.md                    # 项目说明文档
├── config/
│   └── providers.example.yaml   # 订阅池与监听端口编排模板（复制为 providers.yaml）
├── manager/
│   ├── Dockerfile               # proxy-manager 容器镜像定义
│   ├── requirements.txt         # Python 依赖（PyYAML 等）
│   ├── __init__.py
│   ├── config_loader.py         # 加载 .env 与 providers.yaml 并自动生成缺失密钥
│   ├── generator.py             # 渲染 mihomo/config.yaml、客户端 YAML 与 Nginx/UI 配置
│   ├── main.py                  # CLI 与常驻调度入口（--render/--bench/--selftest 等）
│   ├── mihomo_api.py            # Mihomo REST API 客户端封装
│   ├── notify.py                # SMTP 邮件与 ServerChan 通知模块
│   ├── server.py                # HTTP 服务：提供 nas.yaml / nas-ios.yaml / nas-gaming.yaml
│   ├── traffic.py               # 1s 流量采样、测速流量过滤与高带宽告警
│   └── watchdog.py              # 活跃时段探测、吞吐测速与配额主备自动切换
├── rules/
│   ├── ai_google.yaml           # AI（OpenAI/Claude/Gemini 等）与 Google 规则集
│   ├── direct.yaml              # 国内直连、政府教育站点与常见本地服务规则集
│   └── proxy_common.yaml        # 常用境外网站、GitHub、流媒体等代理规则集
├── scripts/
│   └── init.sh                  # 一键初始化脚本（准备目录、下载 MetaCubeXD 与预渲染）
└── tests/
    ├── __init__.py
    └── test_hub.py              # 离线配置渲染、规则不变量、记账与轮换单元测试
```

---

## 快速开始

### 前置条件

- 一台运行 Docker 与 Docker Compose v2（`docker compose`）的 Linux NAS 或主机。
- 已准备至少 1 个主力订阅与 1 个干净 IP / 备用订阅（兼容 Clash / Mihomo YAML 订阅链接）。
- （可选，若需外出使用）路由器拥有公网 IPv4 及 DDNS 域名，支持配置单条端口转发。

### 第 1 步：克隆并运行初始化脚本

```bash
git clone https://github.com/youjin-a-lihua/nas-proxy-hub.git
cd nas-proxy-hub
bash scripts/init.sh
```

`scripts/init.sh` 会自动完成：
1. 检查 `docker` 与 `docker compose` 是否可用。
2. 从 `.env.example` 与 `config/providers.example.yaml` 复制生成 `.env` 与 `config/providers.yaml`（若尚不存在）。
3. 创建运行时目录 `runtime/mihomo/data`、`runtime/profiles`、`runtime/state`、`runtime/secrets`、`runtime/ui` 与 `ui/html`。
4. 自动从 GitHub Releases 下载 MetaCubeXD 静态文件（`compressed-dist.tgz`）解压到 `ui/html/`。
5. 构建 `proxy-manager` 镜像并执行一次 `--render` 预生成初始配置（若 `.env` 中的 `SOCKS_PASSWORD` / `REMOTE_SS_KEY` 留空，会在 `runtime/secrets/` 自动生成高强度随机密钥）。

### 第 2 步：填写个人配置

1. **编辑 `.env`**：至少确认以下必填项：
   - `NAS_LAN_IP`：NAS 在家庭局域网中的固定 IP（例如 `192.168.1.88`）。
   - `LAN_CIDR`：家庭局域网网段（例如 `192.168.1.0/24`）。
   - `REMOTE_ENABLED` / `REMOTE_DOMAIN`：如需外出直连 NAS，保持 `REMOTE_ENABLED=true` 并填入 DDNS 域名；仅局域网使用可设为 `false`。
   - `DEVICES_JSON`：按实际局域网设备 IP 修改映射表。
   - 按需开启 `SMTP_ENABLED` 或 `SERVERCHAN_ENABLED`。
2. **编辑 `config/providers.yaml`**：将示例中的占位订阅地址 `https://...example.com/...` 替换为你自己的订阅链接，并核对端口与分组命名。

### 第 3 步：重新渲染并启动服务

修改完 `.env` 与 `config/providers.yaml` 后，重新渲染一次并拉起三容器：

```bash
docker compose run --rm --no-deps proxy-manager python -m manager.main --render
docker compose up -d
```

### 第 4 步：验证运行状态

```bash
# 查看三容器是否均已 Up
docker compose ps

# 运行自检（校验 Mihomo API、入站监听与基础连通性）
docker exec proxy-manager python -m manager.main --selftest

# 测试通知渠道（可选）
docker exec proxy-manager python -m manager.main --test-notify
```

浏览器打开 `http://<NAS_LAN_IP>:7882`（对应 `UI_PORT`）即可进入 MetaCubeXD 面板查看节点与规则状态。

### 第 5 步：（可选）配置路由器端口转发以支持外出使用

仅当你需要手机/笔记本在外部网络（蜂窝数据、公司 Wi-Fi）通过 `SS-2022` 回连家里 NAS 时需要配置：

1. 在家里的主路由器后台新增 **1 条 IPv4 端口转发规则**：
   - 协议：`TCP + UDP`
   - 外部端口：`47900`（与 `.env` 的 `REMOTE_PORT` 一致）
   - 内部 IP：`<NAS_LAN_IP>`
   - 内部端口：`47900`
2. 切勿将 `7890-7895`（SOCKS5）、`7881`（配置下发）、`7882`（UI）或 `9090`（控制接口）暴露到公网。

---

## 配置说明

### `.env` 环境变量

以下变量定义于 [`./.env.example`](./.env.example)：

| 分组 | 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| **基础镜像与时区** | `TZ` | `Asia/Shanghai` | 容器运行与测速调度使用的时区 |
| | `MIHOMO_IMAGE` | `ghcr.io/metacubex/mihomo:latest` | Mihomo 核心镜像 |
| **网络与端口** | `NAS_LAN_IP` | `192.168.1.88` | NAS 局域网固定 IP，用于生成客户端订阅与绑定监听 |
| | `LAN_CIDR` | `192.168.1.0/24` | 家庭内网 CIDR，用于局域网接入控制 |
| | `MIXED_PORT` | `7890` | Mihomo 主 Mixed (HTTP/SOCKS5) 端口 |
| | `BENCH_PORT` | `7894` | 仅监听 `127.0.0.1` 的测速回环端口 |
| | `SUB_PORT` | `7881` | 客户端 YAML 配置下发 HTTP 端口 |
| | `UI_PORT` | `7882` | MetaCubeXD Web UI 端口 |
| | `MIHOMO_API_PORT` | `9090` | Mihomo External Controller API 端口（监听 `127.0.0.1`） |
| | `MIHOMO_API_SECRET` | 空 | 留空表示仅本机与局域网面板免密访问；建议仅在需要时填写随机串 |
| **外出远程入站** | `REMOTE_ENABLED` | `true` | 是否开启外出 `SS-2022` 入站与客户端远程节点 |
| | `REMOTE_DOMAIN` | `nas.example.com` | 家庭公网 DDNS 域名 |
| | `REMOTE_PORT` | `47900` | `SS-2022` 监听与路由器转发端口 |
| | `REMOTE_SS_KEY` | 空 | 留空时在首次初始化自动生成 16 字节 Base64 密钥并持久化到 `runtime/secrets/remote_ss.key` |
| **局域网认证** | `SOCKS_USER` | `home` | 局域网 SOCKS5 / Mixed 用户名 |
| | `SOCKS_PASSWORD` | 空 | 留空时在首次初始化自动生成 16 位随机密码并持久化到 `runtime/secrets/socks.key` |
| **看门狗与测速** | `PROBE_INTERVAL_SECONDS` | `90` | 活跃时段探针巡检周期（秒） |
| | `BENCH_SLOTS` | `12:30,20:30` | 每日真实下载测速的时间点（HH:MM，逗号分隔） |
| | `ACTIVE_HOURS` | `8-1` | 活跃时段（`8-1` 表示 08:00 至次日 01:00） |
| | `LIGHT_PROBE_INTERVAL` | `3600` | 活跃时段轻量吞吐探测间隔（秒） |
| | `LIGHT_PROBE_RATIO` | `0.30` | 轻量探测低于历史基准的比例阈值 |
| | `QUOTA_MIN_GB` | `20` | 配额池触发自动切换主订阅的最小剩余流量阈值（GB） |
| | `QUOTA_MIN_RATIO` | `0.10` | 配额池触发自动切换主订阅的最小剩余比例阈值（0.10 = 10%） |
| **流量告警** | `ALERT_THRESHOLD_MBPS` | `20` | 高带宽异常触发阈值（代码中按 `MB/s` 计算，默认 `20 MB/s`） |
| | `ALERT_HOLD_SECONDS` | `5` | 连续超阈持续时间（秒） |
| | `ALERT_WINDOW_SECONDS` | `10` | 滑动统计窗口（秒） |
| | `ALERT_COOLDOWN_SECONDS` | `300` | 告警冷却时间（秒），防止重复轰炸 |
| **SMTP 邮件通知** | `SMTP_ENABLED` | `false` | 是否开启邮件通知 |
| | `SMTP_HOST` / `SMTP_PORT` | `smtp.qq.com` / `465` | SMTP 服务器地址与端口 |
| | `SMTP_SSL` | `true` | 是否使用 SSL 加密连接 |
| | `SMTP_USER` / `SMTP_PASSWORD` | 空 | SMTP 登录邮箱与客户端授权码（非登录密码） |
| | `SMTP_FROM` / `SMTP_TO` | 空 | 发件人与收件人邮箱（多个收件人用逗号分隔） |
| **ServerChan 通知** | `SERVERCHAN_ENABLED` | `false` | 是否开启 ServerChan 微信推送 |
| | `SERVERCHAN_SENDKEY` | 空 | ServerChan SendKey |
| **设备统计归类** | `DEVICES_JSON` | `{"192.168.1.9":"Windows","192.168.1.39":"Mac","192.168.1.3":"手机"}` | JSON 对象，将源 IP 映射为设备名称用于看板流量统计 |

### `config/providers.yaml` 订阅编排

以下结构对应 [`./config/providers.example.yaml`](./config/providers.example.yaml)：

#### 1. `quota_pool`（主力配额池）
用于在多个主/备大流量机场之间按剩余配额自动选主与热切。所有池内订阅共用核心监听端口 `quota_pool_port`（默认 `7893`，对外组名 `主流量池`，客户端默认对应 `NAS-主力池`），并在 `127.0.0.1:BENCH_PORT` 映射内部测速入口 `测速入口`。

| 字段 | 必填 | 说明 |
| :--- | :--- | :--- |
| `quota_pool_port`（顶层） | 否 | 配额池统一 SOCKS5 端口，默认 `7893` |
| `quota_pool_client_label`（顶层） | 否 | 客户端展示节点名，默认 `NAS-主力池` |
| `id` | 是 | 内部唯一标识符（如 `pool1`、`pool2`），同时用于生成 `POOL1优选`/`POOL1自动`/`POOL1主力` 代理组 |
| `label` | 是 | 展示名称（如 `主力1`、`主力2`），会出现在配额看板中 |
| `url` | 是 | 机场原始订阅 URL |
| `prefix` | 否 | 节点名前缀（如 `M1 `），用于区分不同订阅来源节点 |
| `node_filter` | 否 | 正则筛选节点（如 `(新加坡\|日本)`） |
| `bench_filter` | 否 | 测速时优先筛选的节点正则（如 `新加坡`） |
| `shared` | 否 | 布尔值；是否与其他人共用流量（仅影响订阅汇总头计算与标注，默认 `false`） |

#### 2. `backups`（独立备用机场列表）
每个条目会生成一个独立代理组、配额监控条目及客户端直连 SOCKS5 入口。

| 字段 | 必填 | 说明 |
| :--- | :--- | :--- |
| `id` / `label` | 是 | 唯一 ID 与标签（如 `backup1` / `备用1`） |
| `url` | 是 | 机场订阅 URL |
| `shared` | 否 | 是否标注为共用机场 |
| `exclude_filter` | 否 | 排除垃圾/通知节点的正则（如 `官网\|套餐\|重置`） |
| `port` | 是 | 在 NAS 上监听的 SOCKS5 端口（示例 `7892`） |
| `client_label` | 是 | 下发给客户端 `PROXY` 分组里的入口名（示例 `NAS-备用1`） |

#### 3. `clean_ai`（干净 AI / Google 出口）
专为风控敏感的 AI（OpenAI / Claude / Gemini）与 Google 搜索/工作区设计，自动按地区创建 `url-test` 测速组与跨区容灾组。

| 字段 | 必填 | 说明 |
| :--- | :--- | :--- |
| `id` / `label` / `url` | 是 | 唯一 ID、标签与干净线路订阅 URL（默认 ID `clean`、标签 `干净出口`） |
| `shared` / `exclude_filter` | 否 | 同上 |
| `port` | 是 | 干净出口 SOCKS5 独立监听端口（示例 `7891`） |
| `client_label` | 是 | 客户端节点名（示例 `NAS-干净出口`） |
| `google_regions` | 否 | Google 优先地区列表（如 `[{name: HK, filter: "香港"}]`） |
| `ai_regions` | 否 | AI 服务地区列表（建议避开 HK，如 `SG`、`JP`、`US`） |
| `fallback_provider` | 否 | 当 `clean_ai` 全部地区不可用时的兜底 `backups` ID（如 `backup1`） |

#### 4. `extra_listeners`（附加专用地区端口）
直接把 `mihomo` 内部的某个策略组映射为一个独立端口并同步暴露给客户端。

| 字段 | 必填 | 说明 |
| :--- | :--- | :--- |
| `name` | 是 | 监听器内部标识（如 `region_jp`） |
| `port` | 是 | 监听端口（示例 `7895`） |
| `proxy` | 是 | 指向的 Mihomo 策略组名（如 `JP自动`） |
| `client_label` | 是 | 客户端对应可选节点名（示例 `NAS-日本`） |

---

## 客户端接入指南

`proxy-manager` 会在 `http://<NAS_LAN_IP>:<SUB_PORT>/`（默认 `7881`）实时生成并托管三份极简客户端配置，客户端**无需也不应手动添加任何机场订阅**。

| 客户端场景 | 推荐软件 | 订阅导入地址 | 说明 |
| :--- | :--- | :--- | :--- |
| **Windows / macOS 日常主力** | Clash Verge | `http://<NAS_LAN_IP>:7881/nas.yaml` | 默认开启 TUN 虚拟网卡，全部流量经 `NAS-自动` 转交 NAS 处理 |
| **Windows / macOS 游戏低干扰** | Clash Verge | `http://<NAS_LAN_IP>:7881/nas-gaming.yaml` | 关闭 `tun.enable`（仅保留系统/应用代理），避免游戏反作弊或联机 NAT 冲突 |
| **iPhone / iPad 移动设备** | Clash Mi | `http://<NAS_LAN_IP>:7881/nas-ios.yaml` | 针对移动端裁剪，不含 `tun:`，内置 `Apple商店` 规则策略 |

### 客户端内策略组说明

1. **`NAS-自动`（推荐默认选中）**：
   - 使用 `fallback` 策略自动探测连通性：**在家优先直连局域网 `SOCKS5`（`NAS-规则`，即 `NAS_LAN_IP:7890`）；外出局域网不可达时自动秒切为 `SS-2022`（`NAS-远程`，即 `REMOTE_DOMAIN:REMOTE_PORT`）**。
   - 如需强制所有流量走特定线路，也可直接在客户端中手动改选 `NAS-干净出口`、`NAS-备用1`、`NAS-主力池` 或 `NAS-日本`（`extra_listeners`）。
2. **`📊 状态看板`（仅作信息展示，勿选作代理节点）**：
   - 将统计节点独立拆入 `📊 状态看板` 分组，实时显示今日/本月用量、按设备拆分用量与各订阅剩余配额，防止客户端切换策略时误选状态节点导致断网。

---

## 日常运维与 CLI 命令

所有管理命令均可直接在项目目录下通过 `docker exec proxy-manager python -m manager.main <参数>`（或 `docker compose exec ...`）执行，全部参数定义于 [`./manager/main.py`](./manager/main.py)：

| 命令 | 说明 |
| :--- | :--- |
| `--render` | 重新读取 `.env` 与 `config/providers.yaml`，渲染全部 Mihomo 配置、客户端 YAML 与 UI 文件后退出 |
| `--selftest` | 针对运行中的 `mihomo` 执行健康检查，验证控制接口、端口监听、订阅节点加载与连通性 |
| `--bench` | 立即触发一轮活跃机场真实下载测速（正常按 `BENCH_SLOTS` 自动执行） |
| `--sync-usage` | 立即拉取所有订阅的剩余流量 Header、刷新状态看板并更新客户端配置 |
| `--report [hours]` | 输出最近 `N` 小时（默认 `24` 小时）的运行摘要报表 |
| `--test-notify` | 发送一条测试通知到已启用的邮件（SMTP）与 ServerChan 渠道 |

### 日常新增 / 替换 / 删除订阅

1. 编辑 `config/providers.yaml`：
   - **新增订阅**：在 `quota_pool` 或 `backups` 下新增一项（若在 `backups` 新增，请分配一个未占用的 `port`，如 `7896`）。
   - **替换订阅**：直接修改对应条目的 `url` 字段。
   - **删除订阅**：删去对应条目即可。
2. 重新渲染并重启容器使配置生效：

```bash
docker compose run --rm --no-deps proxy-manager python -m manager.main --render
docker compose restart mihomo proxy-manager
```

3. 在 Clash Verge / Clash Mi 中刷新一次配置，新的分流入口与配额看板即同步生效。

### 运行本地单元测试（无需 Docker / 真实订阅）

项目使用标准库 `unittest` 与 `PyYAML` 提供离线测试，可在本地开发机直接运行：

```bash
# 使用标准 Python 环境
pip install -r manager/requirements.txt
python -m unittest discover -s tests -v

# 或使用 uv 免手动建 venv
uv run --with pyyaml python -m unittest discover -s tests -v
```

---

## 从现有 NAS 迁移

如果你目前已经有一套正在运行的手动搭建代理：

1. **不要直接覆盖线上正在运行的目录**：先将本仓库克隆到一个全新目录（如 `/volume1/docker/nas-proxy-hub`）。
2. **端口冲突检查**：本系统默认占用 `7890-7895`、`7881-7882`、`9090` 与 `47900`。若旧容器占用了相同端口，请先停用旧容器或修改 `.env` / `config/providers.yaml` 中的对应端口。
3. **平滑迁移配置**：
   - 将旧环境变量与密码整理填入新目录的 `.env`（如希望无缝延续现有客户端连接，可将 `SOCKS_USER`、`SOCKS_PASSWORD`、`REMOTE_SS_KEY`、`REMOTE_PORT` 保持与旧环境一致）。
   - 将现有订阅链接按角色填入 `config/providers.yaml` 的 `quota_pool`、`clean_ai` 与 `backups`。
4. **验证后再切换**：先运行 `bash scripts/init.sh`（或 `--render`）检查渲染出的 `runtime/mihomo/config.yaml`，再停止旧服务并执行 `docker compose up -d` 和 `--selftest`。

---

## 常见问题与排查

**Q1：客户端提示订阅拉取失败（无法访问 `:7881`）？**
- 检查 `proxy-manager` 容器是否健康：`docker compose ps` 与 `docker compose logs --tail=50 proxy-manager`。
- 确认客户端与 NAS 处于同一局域网（`SUB_PORT` 不应暴露在公网），且 NAS 防火墙放行了 `7881` 端口。
- 外出场景下无需刷新 `:7881` 订阅，客户端会自动通过 `NAS-自动` 走 `SS-2022` 端口 `REMOTE_PORT` 连回家里。

**Q2：外出时手机无法通过 `SS-2022` 连回家里？**
- 确认 `.env` 中 `REMOTE_ENABLED=true`、`REMOTE_DOMAIN` 填写正确且 DDNS 已解析到当前家庭公网 IPv4。
- 确认家庭路由器已配置 `TCP + UDP` 的 `REMOTE_PORT`（默认 `47900`）端口转发到 `<NAS_LAN_IP>:47900`。
- 若运营商为大内网 NAT（无公网 IPv4），IPv4 端口转发将无法从公网直达，需要考虑公网中转或内网穿透。

**Q3：为什么测速总是不跑或不在半夜跑？**
- 系统默认仅在 `BENCH_SLOTS`（`12:30,20:30`）执行真实吞吐测速，轻量探测仅在 `ACTIVE_HOURS`（`8-1`）周期执行。
- 如需手动立即测速，执行 `docker exec proxy-manager python -m manager.main --bench`。

**Q4：高带宽告警收不到邮件或 ServerChan 推送？**
- 先检查 `.env` 中 `SMTP_ENABLED=true`（QQ/163 邮箱请填写**客户端授权码**而非邮箱登录密码）或 `SERVERCHAN_ENABLED=true`。
- 运行 `docker exec proxy-manager python -m manager.main --test-notify` 查看终端输出的具体报错。

**Q5：为什么国内政府网站或某些内网地址走了代理？**
- 请确认 `.env` 中 `LAN_CIDR` 填写了准确的家庭内网段；国内常见域名及政府/教育后缀规则由 `rules/direct.yaml` 维护并优先于代理规则匹配。如发现遗漏域名，可补充进 `rules/direct.yaml` 后重启 `mihomo`。

---

## 安全与合规检查清单

- [ ] **隐私文件不入库**：确认 `.env`、`config/providers.yaml`、`runtime/`、`ui/html/` 均已被 `.gitignore` 忽略，绝不把真实订阅链接、SMTP 授权码、`REMOTE_SS_KEY` 或公网域名提交到任何代码仓库。
- [ ] **最小公网暴露面**：路由器仅转发 `REMOTE_PORT`（`SS-2022`，默认 `47900`）用于个人设备加密回连；`7890-7895`、`7881`、`7882`、`9090` 均仅限家庭内网访问。
- [ ] **高强度随机凭证**：保持 `.env` 中 `SOCKS_PASSWORD` 与 `REMOTE_SS_KEY` 留空由初始化自动生成，或使用高强度随机密钥。
- [ ] **合法合规使用**：本项目仅限个人及家庭局域网自用与远程安全访问家庭内网/合规网络研究使用，请严格遵守所在国家与地区的法律法规，切勿用于商业转售或任何非法用途。

---

## 开源协议

基于 [MIT License](./LICENSE) 开源。
