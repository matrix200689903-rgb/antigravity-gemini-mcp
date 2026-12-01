# Antigravity Gemini MCP

**Drive your local Google Antigravity IDE from the Gemini app already on your phone — zero app install, zero timeout disconnects, automatic retry recovery.**

[![Version](https://img.shields.io/badge/version-v1.2.0-10b981)](#whats-new-in-v120--self-healing-20-edge-ip-tunnel)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)](#11-mcp-tools)
[![OAuth](https://img.shields.io/badge/OAuth-2.1%20%2B%20PKCE-blue)](#authentication)
[![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)](#prerequisites-checklist-read-before-installing)

> **[中文文档 (README.zh-CN.md)](README.zh-CN.md)** · Companion native Android client: **[antigravity-remote](https://github.com/zz327455573/antigravity-remote)**

![Antigravity Gemini MCP](docs/hero-banner.jpg)

---

## The Idea

Every mobile remote for a coding agent builds its own chat UI. That means maintaining another frontend, another login, and losing the context of your main AI assistant.

This project flips the pattern: it **exposes your local Google Antigravity IDE as a standard remote MCP server** and lets **the Gemini app be the UI**. Open Gemini on your phone or desktop and say:

> *"Search what changed in Next.js 16 middleware, then have Antigravity apply it to my project, run the tests, and show me the diff."*

Gemini's web search, reasoning, voice input, and your local Antigravity IDE all run **in a single conversation**.

- **Zero install on your phone** — works inside the official Gemini app via Google's custom MCP connector.
- **No cloud PC required** — runs on any Windows machine you leave powered on.
- **Battle-tested for 24/7 unattended reliability (v1.2.0)** — self-healing HTTP/2 tunnel watchdog with `/ready` zombie detection & 20-edge-IP automatic failover, plus 25s hard-capped receipts & 180s fingerprint deduplication.

---

## Live Workflow Demo

![Live Workflow Demo](docs/demo.gif)

*Speak or type on Gemini mobile → OAuth 2.1 Remote MCP → local Antigravity IDE edits files, runs tests, and streams the result back into the same Gemini thread.*

---

## What's New in v1.2.0 — Self-Healing 20-Edge-IP Tunnel

Running Cloudflare Tunnel 24/7 behind restrictive ISPs or VPN/TUN software (like Clash Fake-IP) often fails with `HTTP 530 / Error 1033`: `cloudflared.exe` stays alive in Task Manager, yet holds `readyConnections: 0`, so simple process-name watchdogs never restart it. **v1.2.0 eliminates silent tunnel death:**

1. **Forced HTTP/2 (TCP) + IPv4 (`server/cloudflared.config.example.yml`)**
   - Replaces default UDP/QUIC (`7844/udp`) — frequently throttled or dropped by carriers — with stable TCP HTTP/2.
2. **Real Readiness Probe (`/ready` Zombie Detection)**
   - `server/watch_cloudflared.py` probes `http://127.0.0.1:20241/ready` directly (bypassing system proxies). Whenever `readyConnections == 0` past the 30s startup grace window, it terminates the zombie process automatically.
3. **20-Node Official Edge IP Failover Pool (Fake-IP Safe)**
   - Rotates across **20 official Cloudflare Tunnel edge IPs** (`region1` ×10 + `region2` ×10 paired into 10 dual-region slots + 1 auto slot) using direct `--edge <ip>:7844` flags — completely bypassing local DNS/Fake-IP hijacking while keeping your Gemini MCP URL and OAuth session untouched.

---

## Built for Real Mobile Networks (v1.1.0)

Mobile MCP clients and cloud proxies silently drop connections if a tool call hangs for 50–60 seconds — and tapping **Retry** in naive implementations spawns duplicate coding sessions. **v1.1.0 solves both permanently:**

![v1.1.0 Anti-Timeout & Auto-Resume](docs/v110-anti-timeout.jpg)

1. **25s Hard-Capped Receipts (`MAX_TOTAL_WAIT_SEC = 25`)**
   - Total request time (task dispatch + status polling) is strictly capped at **25 seconds**.
   - If the task finishes within 25s, you get the complete final output in one turn.
   - If it is still running at 25s (or dispatch alone took most of the budget), the gateway immediately returns a structured receipt (`ok: true`, `status: "running"`, `conversation_id`, `is_running`, `total_steps`, `recent_tools`) before any client or proxy timeout can fire.
2. **180s Fingerprint Dedup & Auto-Resume (`DEDUP_TTL_SEC = 180`)**
   - `create_and_send_task` and `send_message` maintain an in-memory SHA-256 fingerprint cache guarded by an `asyncio.Lock` and concurrent `pending` coalescing.
   - Retrying the same request within **180 seconds** never spawns a second session or duplicate message — it automatically claims the existing `conversation_id` (`"deduplicated": true`), resumes polling with the remaining budget, or returns the finished result immediately.

---

## Dual-Channel Ecosystem

One lightweight local FastAPI gateway (`127.0.0.1:18900`) powers **both** mobile workflows side by side:

![Dual-Channel Ecosystem](docs/dual-channel-ecosystem.png)

- **[antigravity-gemini-mcp](https://github.com/zz327455573/antigravity-gemini-mcp)** (this repo) — zero-install remote MCP endpoint (`/mcp`) for Gemini Mobile/Web or any OAuth 2.1 MCP client.
- **[antigravity-remote](https://github.com/zz327455573/antigravity-remote)** — native Android client (`/api/*`) when you also want **full-disk file browsing (`C:\`, `D:\`)**, **two-way file transfers**, **resumable background downloads**, and **live model quota switching**.

---

## 11 MCP Tools

| Tool | Purpose | Key Parameters |
|---|---|---|
| `list_projects` | Discover Antigravity workspace directories | `keyword` (optional) |
| `create_project` | Create a new workspace folder under `workspace_roots` | `name`, `root_path` (optional) |
| `list_conversations` | List recent conversations with live status | `limit` (default 20, max 80) |
| `create_and_send_task` | Create a session & dispatch a task (180s dedup + 25s cap) | `prompt`, `project_path`, `title`, `model` (`default`/`fast`/`strong`), `wait_seconds` (`0–25`) |
| `send_message` | Send a follow-up prompt (180s dedup + 25s cap) | `conversation_id`, `content`, `model`, `wait_seconds` (`0–25`) |
| `get_task_result` | Poll live status & read chunked response | `conversation_id`, `offset`, `max_chars`, `wait_seconds` (`0–25`) |
| `stop_task` | Cancel a running conversation & confirm IDLE | `conversation_id` |
| `list_files` | List files and subdirectories on the host | `path` |
| `read_file_snippet` | Read up to 200 lines of a text file | `path`, `start_line`, `end_line` |
| `search_in_files` | Fast case-insensitive text search across a folder/file | `path`, `query`, `file_ext`, `max_results` |
| `check_server_health` | Inspect active `hub_*.json` instances, PIDs, ports & running tasks | `detail` |

- **Multi-window routing** by `project_path` (`hub_*.json` RPC + `agentapi.bat`), plus automatic newline folding so `cmd /c agentapi.bat` never truncates multi-line prompts.

---

## Compared with Google's Remote Control

| | Google Remote Control | **This (MCP bridge)** |
|---|---|---|
| Where you type | Antigravity's own web UI | **Gemini — search, voice, reasoning, tools, same thread** |
| Install on phone | Add to home screen | **Nothing** |
| Combine web research + code change in 1 turn | — | ✅ |
| Read & search files directly off host | — | ✅ `list_files` / `read_file_snippet` / `search_in_files` |
| Mobile timeout & retry protection | Built-in web socket | ✅ **25s hard-cap receipts + 180s dedup auto-resume** |
| Access surface | Google's own client | Google's **officially supported** custom MCP connector |
| Setup | Zero | Self-hosted gateway + HTTPS endpoint (~3 min) |

The two are complementary: use the **MCP bridge** for *"think + research + dispatch from Gemini"*, and **Remote Control** or **Antigravity Remote APK** for inspecting full diffs and transferring build artifacts.

---

## Prerequisites Checklist (Read Before Installing)

Make sure you have all of the following before setting up — otherwise Gemini will not be able to reach your machine:

| Requirement | Details |
|---|---|
| **Always-on Windows 10/11 PC** | A home desktop, mini PC, laptop, or Windows cloud PC. **Disable auto-sleep / lid-close sleep** (locking the screen is fine, sleeping drops the tunnel). **Windows only** — macOS and Linux are not supported yet (`agentapi.bat` + Win32 watchdog). |
| **Google Antigravity IDE open** | Antigravity IDE must stay running on that Windows machine (the gateway routes tasks to active `hub_*.json` instances). |
| **Python 3.9+** | Installed and available in `PATH` (`python` / `pythonw`). |
| **Public HTTPS Tunnel + Domain** | Gemini's cloud backend rejects plain HTTP and self-signed certs. For permanent use, you need **`cloudflared`** + **a domain managed on Cloudflare** (a free `trycloudflare.com` quick tunnel works for a 5-minute test, but its URL changes on every restart). |
| **Gemini Account with Custom MCP** | Must be added once on the **web** (`gemini.google.com` → Settings → Connected Apps → Add a custom app; the mobile app syncs it automatically). Some restricted regions or managed Workspace accounts may have custom connectors disabled. |

---

## Authentication

No shared secret is pasted into Gemini. The bridge implements full **OAuth 2.1**:

- `/.well-known/oauth-protected-resource` (RFC 9728)
- `/.well-known/oauth-authorization-server` (RFC 8414)
- **PKCE (`S256` / `plain`)** + **RFC 7591 Dynamic Client Registration**

Token lifetimes: access **30 days**, refresh **180 days**. During authorization, the consent page verifies the `auth_token` from your local `server/config.json` — make it long and random.

---

## Quick Start (3 Steps)

### 1. Start the Local Gateway

```bash
cd server
pip install -r requirements.txt
copy config.example.json config.json
```

Edit `server/config.json`:

```json
{
  "host": "127.0.0.1",
  "port": 18900,
  "auth_token": "use-a-long-random-string",
  "workspace_roots": ["D:\\YourWorkspace"],
  "default_model": "MODEL_PLACEHOLDER_M526"
}
```

Open Antigravity IDE, then start the gateway:

```bash
python gateway.py
```

*(Optional silent Win32 background watchdogs with zero console windows: `watch_gateway.py`, `watch_cloudflared.py`, `launch_hidden.vbs`.)*

### 2. Expose a Public HTTPS Endpoint

**Option A — 5-minute quick test (no domain needed, temporary URL):**

```bash
winget install Cloudflare.cloudflared
cloudflared tunnel --url http://127.0.0.1:18900
```

**Option B — Permanent named tunnel on your own Cloudflare domain (recommended):**

```bash
cloudflared tunnel login
cloudflared tunnel create agy-remote
cloudflared tunnel route dns agy-remote your-domain.example.com
```

Copy `server/cloudflared.config.example.yml` to `%USERPROFILE%\.cloudflared\config.yml`, fill in your tunnel UUID and domain (keep `protocol: http2` and `edge-ip-version: "4"`), then run:

```bash
cloudflared tunnel run agy-remote
```

*(For 24/7 self-healing with 20-edge-IP failover, schedule `pythonw.exe server\watch_cloudflared.py` every 1 minute in Windows Task Scheduler, setting `CLOUDFLARED_EXE` and `CLOUDFLARED_TUNNEL` env vars if needed.)*

### 3. Connect Gemini

1. Open **gemini.google.com** → Settings → **Connected Apps** → **Add a custom app**
2. Enter `https://your-domain.example.com/mcp`
3. Complete the OAuth authorization page using your `auth_token`
4. The connector immediately syncs to your **Gemini mobile app**

---

## FAQ

**Does this need a cloud PC?**  
No. Any Windows machine left powered on works — a home desktop, mini PC, or laptop.

**Why does Gemini require a real HTTPS certificate?**  
Gemini's cloud backend invokes your `/mcp` endpoint over the public internet and rejects plain HTTP or self-signed certificates. Cloudflare Tunnel provisions a valid TLS cert for free.

**Can a remote task break the MCP connection?**  
Yes — if you instruct a Gemini-dispatched session to edit or restart `gateway.py` or `mcp_bridge.py` directly, restarting the process drops its own live connection. Keep those two files out of remote self-modification scope unless explicitly restarting via an external watchdog.

**Only Gemini?**  
No — `/mcp` is standard Streamable HTTP MCP with OAuth 2.1 discovery, so Claude, Cursor, or any compatible remote MCP client can connect.

---

## Security

- Never commit `server/config.json`, `server/oauth_store.json`, real domains, public IPs, or tokens.
- Keep `gateway.py` bound to `127.0.0.1` and expose it only through an HTTPS tunnel.

## License

MIT — see [LICENSE](LICENSE).
