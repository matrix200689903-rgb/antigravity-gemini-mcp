# Antigravity Gemini MCP (v2.0 — 100% Official `agy` CLI Engine)

**不用在手机安装任何第三方 App，也无需在电脑桌面常开笨重的 IDE 窗口 —— 直接用手机端/网页端官方 Gemini，通过标准 Remote MCP 远程指挥本机官方 Google Antigravity CLI (`agy`) 写代码、跑测试、看 Git Diff。**

[![Version](https://img.shields.io/badge/version-v2.0.0-10b981)](#v200-核心升级100-官方合规无头引擎--全栈安全加固)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)](#17-个-mcp-工具含双引擎无缝接力)
[![OAuth](https://img.shields.io/badge/OAuth-2.1%20%2B%20PKCE-blue)](#安全与鉴权机制)
[![Compliance](https://img.shields.io/badge/Antigravity%20ToS-Section%206%20Compliant-2563eb)](#v200-核心升级100-官方合规无头引擎--全栈安全加固)

> **[English README](README.md)**

![Antigravity Gemini MCP](docs/hero-banner.jpg)

---

## v2.0.0 核心升级：100% 官方合规无头引擎 + 全栈安全加固

对照 Google Antigravity 2026 年 12 月最新服务条款（Section 6），`v2.0.0` 彻底重写了底层执行与安全边界：

1. **100% 落在官方白名单内的 `agy` 无头流式内核（`server/agy_runner.py`）**
   - **零私有接口灰区**：彻底移除了旧版扫描 `daemon/hub_*.json` 窃取 `csrfToken`、调用非公开内部 `/exa.language_server_pb...` RPC、以及用正则硬扒 `conversations/*.db` 二进制 Blob 的全部代码。
   - **纯正官方接口**：完全通过条款明文允许的未修改官方 CLI 无头模式（`agy -p <prompt> --output-format stream-json --mode auto --sandbox`）执行任务与多轮续接（`--conversation <id>`）。
   - **无需常开桌面 IDE 窗口**：纯后台按需拉起无窗口子进程，内存占用极低；采用 `asyncio.create_subprocess_exec` 数组直传参数（告别旧版 `cmd /c agentapi.bat` 压扁多行代码块与批处理元字符注入问题）。
2. **公网暴露级安全加固（`server/security.py` + `server/mcp_bridge.py`）**
   - **工作区路径沙箱（`workspace_roots`）**：所有文件浏览、代码片段读取、全文搜索、项目创建及上传下载默认严格限制在 `workspace_roots` 内（解析符号链接防穿越），并硬编码拉黑网关自身 `config.json` / `oauth_store.json` 与 `~/.ssh`、`~/.cloudflared` 等敏感目录，防御网页联网检索时的 Prompt Injection 窃密。
   - **严格 OAuth 2.1 + 防爆破限流**：强制校验客户端 `redirect_uri` 白名单（防开放重定向）、强制 `S256` PKCE、修复机密客户端空 `client_secret` 绕过、移除未鉴权 `/gso` 代理、禁止 URL `?token=` 传密，并内置滑动窗口密码错误限流（`429 Too Many Requests`）。
3. **保留并增强移动端防断连与自愈隧道**
   - 继承 **25 秒硬封顶结构化回执** + **180 秒 SHA-256 任务指纹去重续接**；
   - 修复 `watch_cloudflared.py` 连续失败计数持久化问题与 `watch_gateway.py` 进程名校验；
   - 新增 **`list_models`** 与 **`git_status_diff`**（100ms 内秒看仓库变更，无需专门跑一轮 Agent）。

---

## 17 个 MCP 工具（含双引擎无缝接力）

| 工具名称 | 只读 | 消耗 `agy` 额度 | 功能说明 | 核心参数 |
|---|---|---|---|---|
| `list_projects` | ✅ | 否 | 列出 `workspace_roots` 下的工作区项目 | `keyword`（可选） |
| `create_project` | ❌ | 否 | 在受控 `workspace_roots` 内新建项目目录 | `name`, `root_path`（可选） |
| `list_models` | ✅ | 否 | 列出本机 `agy` 可用模型及 `default`/`fast`/`strong` 档位映射 | — |
| `list_conversations` | ✅ | 否 | 列出活跃及历史 `agy` 会话 | `limit`（默认 20，最大 80） |
| `create_and_send_task` | ❌ | **是** | 新建无头 `agy` 会话并派发多行任务（若存在 `HANDOFF.md` 自动注入交接上下文） | `prompt`, `project_path`, `title`, `model`, `wait_seconds` |
| `send_message` | ❌ | **是** | 对已有会话继续追问（`agy --conversation <id>`，含防重） | `conversation_id`, `content`, `model`, `wait_seconds` |
| `get_task_result` | ✅ | 否 | 查询实时流式进度、工具调用轨迹与分段输出 | `conversation_id`, `offset`, `max_chars`, `wait_seconds` |
| `stop_task` | ❌ | 否 | 安全终止正在运行的 `agy` 任务进程 | `conversation_id` |
| `list_files` | ✅ | 否 | 浏览沙箱工作区内的目录结构 | `path` |
| `read_file_snippet` | ✅ | 否 | 读取工作区内文件代码片段（单次最多 200 行） | `path`, `start_line`, `end_line` |
| `search_in_files` | ✅ | 否 | 在工作区内快速不区分大小写搜索代码文本 | `path`, `query`, `file_ext`, `max_results` |
| `git_status_diff` | ✅ | 否 | 秒级查看工作区仓库 `git status` 与 `git diff` | `path`, `staged`, `max_chars` |
| `check_server_health` | ✅ | 否 | 检查本机 `agy` CLI 版本、沙箱状态与运行中任务数 | `detail` |
| **`sync_handoff_state`** | ❌ | **否（接力核心）** | 读取或更新项目根目录下的共享交接单 `HANDOFF.md`（自动附带实时 `git status` 与最近 5 条提交） | `path`, `action` (`read`/`update`), `goal`, `completed_items`, `next_steps` |
| **`write_workspace_file`** | ❌ | **否（直接接手）** | 不调用 `agy`，直接由 Gemini 在沙箱工作区内新建/覆盖/追加文件（禁止写 `.git`） | `path`, `content`, `mode` (`overwrite`/`create_only`/`append`) |
| **`edit_workspace_file`** | ❌ | **否（直接接手）** | 不调用 `agy`，直接对现有源码做精确块替换（自动无损保留 Windows CRLF 行尾并返回 diff 预览） | `path`, `old_text`, `new_text`, `replace_all` |
| **`run_workspace_test`** | ❌ | **否（直接验证）** | 不调用 `agy`，直接执行白名单验证器（`pytest`/`unittest`/`ruff`/`mypy`/`go_test`/`cargo_test`/`npm_test`） | `path`, `runner`, `target`, `keyword`, `timeout_seconds` |

---

## Gemini Task 模式 ↔ `agy` 双引擎接力用法

本地项目目录（如 `D:\AI\你的项目`）天然就是云端 Gemini 与本机 `agy` 的**零延迟共享目录**：

1. **手机端编排派单给 `agy`（正向派活 / 定时排程）**：
   > *“在 `D:\AI\你的项目` 用 `sync_handoff_state` 写好重构目标和步骤，然后调用 `create_and_send_task` 派给 `agy` 执行，完成后把测试结果汇总发我。”*
2. **当 `agy` 额度耗尽时，让手机 Gemini Task 模式原地接棒收尾（零 `agy` 额度消耗）**：
   > *“本机 `agy` 没额度了，请调用 `sync_handoff_state` 和 `git_status_diff` 查看 `D:\AI\你的项目` 当前进度，直接用 `read_file_snippet`、`edit_workspace_file` 和 `run_workspace_test` 把剩下的任务改完跑通测试，最后更新 `HANDOFF.md`。”*

---

## 三步快速部署

### 1. 安装官方 `agy` CLI 并登录（仅首次）

```powershell
irm https://antigravity.google/cli/install.ps1 | iex
agy --version
```

> 如已在桌面端登录过 Google Antigravity，CLI 会通过统一认证层自动共享本机登录态；也可在终端运行一次 `agy` 完成登录。

### 2. 配置并启动本地网关

推荐使用 `uv`（或标准 `pip`）：

```powershell
uv sync --extra dev
copy server\config.example.json server\config.json
```

编辑 `server/config.json`（务必替换 `auth_token` 为至少 16 位的随机强密码，并填写允许访问的 `workspace_roots`）：

```json
{
  "host": "127.0.0.1",
  "port": 18900,
  "auth_token": "请替换为高强度随机长密码",
  "workspace_roots": ["D:\\AI"],
  "restrict_to_workspace_roots": true,
  "agent_mode": "auto",
  "sandbox": true,
  "model_tiers": {
    "default": "",
    "fast": "gemini-4-hydrogen-medium",
    "strong": "gemini-4-carbon-high"
  }
}
```

运行测试与启动网关：

```powershell
uv run pytest -q
uv run python server/gateway.py
```

### 3. 通过 Cloudflare Tunnel 接入 Gemini

```powershell
# 快速临时测试：
cloudflared tunnel --url http://127.0.0.1:18900

# 或使用自有域名固定隧道（见 server/cloudflared.config.example.yml）：
cloudflared tunnel run agy-remote
```

打开 **gemini.google.com** → **Settings** → **Connected Apps** → **Add a custom app**，填入 `https://你的域名/mcp`，在弹出的 OAuth 2.1 授权页输入 `auth_token` 即可同步至手机 Gemini App。

---

## 合规与安全守则

- **严格个人单账号自用**：请勿将 `/mcp` 端点共享给他人共用额度，遵守 Antigravity 服务条款第 6 条（禁止额度共享/拼车及裸模型 API 反代）。
- **切勿提交敏感配置**：`server/config.json`、`server/oauth_store.json`、日志文件均已加入 `.gitignore`。

## License

MIT — see [LICENSE](LICENSE).
