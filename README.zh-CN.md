# Antigravity Gemini MCP

**不用在手机安装任何第三方 App，直接用手机里现成的 Gemini，通过官方远程 MCP 连接器指挥本地 Google Antigravity IDE 写代码、跑测试、查文件。**

[![Version](https://img.shields.io/badge/version-v1.2.0-10b981)](#v120-核心升级自愈型-20-节点-http2-隧道看门狗)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)](#11-个-mcp-工具)
[![OAuth](https://img.shields.io/badge/OAuth-2.1%20%2B%20PKCE-blue)](#鉴权机制)
[![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)](#前置条件检查清单部署前必看)

> **[English README](README.md)** · 同源原生安卓全盘遥控客户端：**[antigravity-remote](https://github.com/zz327455573/antigravity-remote)**

![Antigravity Gemini MCP](docs/hero-banner.jpg)

---

## 为什么做这个项目？

市面上的远程写代码工具几乎全都在“自己重画一套聊天界面”，结果手机上多装一个软件，还割裂了你原本的 AI 对话上下文。

**这个项目反其道而行之：不造新界面，而是把本地 Antigravity 封装成标准 Remote MCP 服务，直接让手机里现成的 Gemini 当遥控界面。** 对着手机说一句：

> *“先联网查一下 Next.js 16 中间件的最新改动，然后让 Antigravity 帮我改到项目里、跑一遍测试，最后把 diff 发给我看。”*

Gemini 自带的联网搜索、语音输入、逻辑推理和本地 Antigravity 编码执行，**在同一个对话里一气呵成**。

- **手机端零安装**：不装 APK、不加主屏幕网页，直接挂进官方 Gemini App。
- **不需要云电脑**：家里台式机、公司电脑、闲置小主机，只要开着 Windows 就能用。
- **v1.2.0 无人值守 7×24 稳定性拉满**：HTTP/2 强制 TCP + `/ready` 假活识破 + 20 个官方 Cloudflare 边缘 IP 自动轮换看门狗，配合 25 秒硬封顶必交回执与 180 秒指纹防重续接，彻底告别 `530 / 1033` 掉线和弱网重试双发。

---

## 实时工作流演示

![Live Workflow Demo](docs/demo.gif)

*手机 Gemini 下达指令 → OAuth 2.1 安全隧道直达本地网关 → Antigravity 自动改代码并跑完单元测试 → 结果直接回到原对话。*

---

## v1.2.0 核心升级：自愈型 20 节点 HTTP/2 隧道看门狗

长期跑 Cloudflare Tunnel 最头疼的故障是 **`HTTP 530 / error code: 1033` 假活断连**：`cloudflared.exe` 进程明明还在任务管理器里，但实际活跃连接 `readyConnections` 已经掉成 `0`，传统只查进程名的看门狗永远不会重启它。**v1.2.0 从底层彻底治好：**

1. **强制 HTTP/2 (TCP) + IPv4（附模板 `server/cloudflared.config.example.yml`）**
   - 告别国内网络极易被限速/掐断的默认 UDP/QUIC，改走更稳的 TCP HTTP/2。
2. **真健康探测（识破进程假活）**
   - `server/watch_cloudflared.py` 绕过系统代理直接探测 `http://127.0.0.1:20241/ready`，只要超过 30 秒启动宽限期仍返回非 `200` 或 `readyConnections == 0`，立刻强杀假活进程。
3. **20 个官方边缘 IP 自动轮换池（免疫 Fake-IP DNS 劫持）**
   - 内置 Cloudflare Tunnel 官方 `region1` ×10 + `region2` ×10 共 **20 个真实边缘 IP**（组成 10 组双活槽位 + 1 组自动模式），通过 `--edge <ip>:7844` 直连，彻底绕开 Clash/VPN 等工具的 `198.18.x.x` Fake-IP DNS 漂移。某个节点不通自动切下一组，**Gemini 侧域名与 OAuth 授权零感知、无需重新配置**。

---

## 专为移动弱网打造（v1.1.0）

手机端调远程 MCP 最常见两个致命坑：① 长任务在 50–60 秒附近直接被客户端/代理掐断；② 断连后用户点“重试”，本地又重复建了一个一模一样的会话。**v1.1.0 从协议层彻底解决：**

![v1.1.0 Anti-Timeout & Auto-Resume](docs/v110-anti-timeout.jpg)

1. **单次请求总耗时严格封顶 25 秒（`MAX_TOTAL_WAIT_SEC = 25`）**
   - 从进入 `create_and_send_task`、`send_message`、`get_task_result` 第一行开始计时，“派发动作耗时 + 轮询等待耗时”之和严格不超过 **25 秒**。
   - 25 秒内干完直接返回完整最终结果；若仍在执行中（或派发本身耗尽预算），**到点立刻安全收口**，返回含 `ok: true`、`status: "running"`、`conversation_id`、`is_running`、`total_steps`、`recent_tools` 的结构化回执，绝不把连接拖死。
2. **180 秒内存级「任务指纹防重 + 断连续接」（`DEDUP_TTL_SEC = 180`）**
   - 对 `create_and_send_task` 与 `send_message` 生成 SHA-256 指纹，并配合 `asyncio.Lock` 与并发 `pending` 事件合并等待。
   - 180 秒内因断连或手抖重试相同请求：**严禁重复建会话或重发消息**，自动认领既有 `conversation_id`（标注 `"deduplicated": true`）并按剩余预算续接结果，已完成的直接吐出答案。

---

## 双通道生态：同一套网关，两种操控体验

本地一个轻量 FastAPI 网关（`127.0.0.1:18900`）同时驱动两条远程链路：

![Dual-Channel Ecosystem](docs/dual-channel-ecosystem.png)

- **[antigravity-gemini-mcp](https://github.com/zz327455573/antigravity-gemini-mcp)**（本仓库）：面向 Gemini 手机端 / 网页端及其他支持 Remote MCP 的客户端（`/mcp`），**零安装、语音+联网+派活一体化**。
- **[antigravity-remote](https://github.com/zz327455573/antigravity-remote)**：原生 Android 客户端（`/api/*`），提供 **全盘浏览（`C:\`、`D:\`、桌面）**、**手机 ↔ 电脑双向传文件**、**锁屏不断连的后台断点续传下载** 以及 **实时模型与剩余额度切换**。

---

## 11 个 MCP 工具

| 工具名称 | 功能说明 | 核心参数 |
|---|---|---|
| `list_projects` | 列出本地 Antigravity 工作区项目目录 | `keyword`（可选关键词过滤） |
| `create_project` | 在 `workspace_roots` 下新建项目目录 | `name`, `root_path`（可选） |
| `list_conversations` | 列出最近会话及实时运行状态 | `limit`（默认 20，最大 80） |
| `create_and_send_task` | 新建会话并派发任务（含 180s 防重 + 25s 硬封顶） | `prompt`, `project_path`, `title`, `model` (`default`/`fast`/`strong`), `wait_seconds` (`0–25`) |
| `send_message` | 向已有会话发送追问指令（含 180s 防重 + 25s 硬封顶） | `conversation_id`, `content`, `model`, `wait_seconds` (`0–25`) |
| `get_task_result` | 查询实时状态并分页拉取最新输出 | `conversation_id`, `offset`, `max_chars`, `wait_seconds` (`0–25`) |
| `stop_task` | 中止正在运行的会话并确认进入 IDLE | `conversation_id` |
| `list_files` | 浏览电脑指定目录下的文件与子目录 | `path` |
| `read_file_snippet` | 读取文本文件片段（单次最多 200 行） | `path`, `start_line`, `end_line` |
| `search_in_files` | 在目录或文件中快速不区分大小写搜索文本 | `path`, `query`, `file_ext`, `max_results` |
| `check_server_health` | 检查在线 `hub_*.json` 实例、PID、端口与运行中任务 | `detail` |

- **多窗口自动路由**：按 `project_path` 自动匹配对应 `hub_*.json` 实例，派发前自动折叠换行并前置单行工作区约束，避免 Windows `cmd /c agentapi.bat` 截断多行指令。

---

## 前置条件检查清单（部署前必看）

下手前请先确认以下 5 项条件都满足，否则 Gemini 手机端无法连上你的电脑：

| 前置条件 | 具体说明 |
|---|---|
| **一台不休眠的 Windows 10/11 电脑** | 家用台式机、闲置小主机、笔记本或 Windows 云电脑均可。**必须关闭系统自动休眠/合盖睡眠**（锁屏不影响，休眠会断连）。**目前仅支持 Windows**（依赖 `agentapi.bat` 与 Win32 看门狗，暂不支持 macOS / Linux）。 |
| **保持 Google Antigravity IDE 开启** | Antigravity 窗口需常驻运行，网关通过本地 `hub_*.json` 调度在线实例。 |
| **Python 3.9+** | 已安装并加入环境变量 `PATH`（`python` / `pythonw` 可用）。 |
| **公网 HTTPS 隧道 + 自有域名** | Gemini 后端不接受纯 HTTP 或自签名证书。长期稳定使用需安装 **`cloudflared`** 并准备**一个托管在 Cloudflare 的域名**（没有域名可先用 `trycloudflare.com` 免费临时域名体验 5 分钟，但每次重启地址都会变）。 |
| **支持自定义 MCP 的 Gemini 账号** | 首次添加必须在**网页端** `gemini.google.com` 操作（手机 App 无添加入口，网页添加后自动同步到手机）。请确认账号已开放 `Connected Apps → Add a custom app`（部分受限地区或企业 Workspace 账号默认关闭）。 |

---

## 鉴权机制

无需把明文密码填进 Gemini，网关内置完整 **OAuth 2.1**：

- `/.well-known/oauth-protected-resource`（RFC 9728）
- `/.well-known/oauth-authorization-server`（RFC 8414）
- **PKCE（`S256` / `plain`）** + **RFC 7591 动态客户端注册**
- 令牌有效期：Access Token **30 天**，Refresh Token **180 天**。授权页面仅需输入你在 `server/config.json` 中设置的 `auth_token`。

---

## 三步快速部署

### 1. 启动本地网关

```bash
cd server
pip install -r requirements.txt
copy config.example.json config.json
```

编辑 `server/config.json`（务必设置高强度 `auth_token`）：

```json
{
  "host": "127.0.0.1",
  "port": 18900,
  "auth_token": "use-a-long-random-string",
  "workspace_roots": ["D:\\YourWorkspace"],
  "default_model": "MODEL_PLACEHOLDER_M526"
}
```

先打开 Antigravity IDE，再运行：

```bash
python gateway.py
```

*（仓库附带 `watch_gateway.py`、`watch_cloudflared.py`、`launch_hidden.vbs` 等 Win32 无黑框静默保活脚本，可配合 Windows 计划任务实现开机自启与自动看门狗。）*

### 2. 暴露公网 HTTPS 入口

**方式 A — 5 分钟快速体验（无需域名，临时随机地址）：**

```bash
winget install Cloudflare.cloudflared
cloudflared tunnel --url http://127.0.0.1:18900
```

**方式 B — 长期固定域名（托管在 Cloudflare 的自有域名，强烈推荐）：**

```bash
cloudflared tunnel login
cloudflared tunnel create agy-remote
cloudflared tunnel route dns agy-remote your-domain.example.com
```

将 `server/cloudflared.config.example.yml` 复制到 `%USERPROFILE%\.cloudflared\config.yml`，填入你的隧道 UUID 和域名（保留 `protocol: http2` 与 `edge-ip-version: "4"`），然后启动：

```bash
cloudflared tunnel run agy-remote
```

*（如需 7×24 自愈与 20 节点边缘 IP 自动轮换：在 Windows 计划任务中每 1 分钟静默执行 `pythonw.exe server\watch_cloudflared.py`，必要时通过环境变量 `CLOUDFLARED_EXE` 和 `CLOUDFLARED_TUNNEL` 指定路径与隧道名。）*

### 3. 接入 Gemini

1. 打开 **gemini.google.com** → 设置 → **Connected Apps（已关联的应用）** → **添加自定义应用**
2. 填入 `https://your-domain.example.com/mcp`
3. 在弹出的 OAuth 授权页输入 `auth_token` 确认授权
4. 添加成功后，**手机端 Gemini App 会自动同步出现该 MCP 工具**，直接语音或打字下达任务即可。

---

## 安全提醒

- 严禁提交 `server/config.json`、`server/oauth_store.json`、真实域名、公网 IP 或任何令牌。
- 网关默认仅监听 `127.0.0.1`，通过隧道暴露公网后 `auth_token` 是唯一门禁，请使用足够长的随机字符串。
- **远程自改保护**：不要让通过 Gemini MCP 派发进来的远程会话直接修改或重启正在服务它的 `gateway.py` / `mcp_bridge.py`，否则会立即切断当前通信链路。

## License

MIT — see [LICENSE](LICENSE).
