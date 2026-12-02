# Antigravity Gemini MCP (v2.0 — 100% Official `agy` CLI Engine)

**Drive your local Google Antigravity CLI (`agy`) directly from the official Gemini app on your phone or web — zero phone app install, zero desktop IDE window required, 100% compliant with Antigravity Terms of Service.**

[![Version](https://img.shields.io/badge/version-v2.0.0-10b981)](#whats-new-in-v200)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6f42c1)](#17-mcp-tools-including-dual-engine-relay)
[![OAuth](https://img.shields.io/badge/OAuth-2.1%20%2B%20PKCE-blue)](#security--compliance)
[![Compliance](https://img.shields.io/badge/Antigravity%20ToS-Section%206%20Compliant-2563eb)](#whats-new-in-v200)

> **[中文文档 (README.zh-CN.md)](README.zh-CN.md)**

![Antigravity Gemini MCP](docs/hero-banner.jpg)

---

## What's New in v2.0.0

1. **100% Compliant Official `agy` Headless Engine (`server/agy_runner.py`)**
   - **Zero undocumented internals**: Completely removes `daemon/hub_*.json` CSRF scraping, private `/exa.language_server_pb.*` RPC calls, `cmd /c agentapi.bat`, and raw SQLite blob scraping.
   - **Pure official headless CLI**: Runs the unmodified official `agy` binary via `agy -p <prompt> --output-format stream-json --mode auto --sandbox` and resumes threads with `--conversation <id>`, matching the explicitly permitted headless & subagent delegation interfaces in Section 6 of the Google Antigravity Additional Terms of Service.
   - **No desktop IDE required & full multi-line fidelity**: Spawns background processes directly via `asyncio.create_subprocess_exec` (preserving multi-line Markdown/code blocks verbatim with zero `cmd.exe` truncation or injection).
2. **Hardened Security & Workspace Sandboxing (`server/security.py`, `server/mcp_bridge.py`)**
   - **Filesystem sandbox (`workspace_roots`)**: Restricts all MCP & REST file tools (`list_files`, `read_file_snippet`, `search_in_files`, `create_project`, `/api/files*`, `/api/upload`) to configured `workspace_roots` (resolving symlinks) and hard-blocks gateway state (`config.json`, `oauth_store.json`) and sensitive credential folders (`~/.ssh`, `~/.cloudflared`, `~/.gemini/antigravity*`).
   - **Strict OAuth 2.1 + Brute-Force Protection**: Enforces registered `redirect_uri` validation, mandatory `S256` PKCE, confidential `client_secret` verification, loopback-only default bind (`127.0.0.1`), header-only auth (no `?token=` query leaks), and sliding-window auth rate limiting (`429`).
3. **13 Async MCP Tools + Mobile Anti-Timeout**
   - Keeps **25s hard-capped receipts** + **180s SHA-256 fingerprint deduplication**;
   - Adds **`list_models`** and **`git_status_diff`** (instant repo status & diff without spawning an agent turn).

---

## 17 MCP Tools (Including Dual-Engine Relay)

| Tool | Read-Only | Uses `agy` Quota | Purpose |
|---|---|---|---|
| `list_projects` | ✅ | No | Discover project directories under `workspace_roots` |
| `create_project` | ❌ | No | Create a new project folder inside `workspace_roots` |
| `list_models` | ✅ | No | List available `agy` models and `default`/`fast`/`strong` tier mappings |
| `list_conversations` | ✅ | No | List active and saved `agy` conversations |
| `create_and_send_task` | ❌ | **Yes** | Start a headless `agy` session & stream progress (auto-attaches `HANDOFF.md` context if present) |
| `send_message` | ❌ | **Yes** | Send a follow-up prompt via `agy --conversation <id>` (25s receipt + 180s dedup) |
| `get_task_result` | ✅ | No | Poll live status, recent tools, token usage & chunked output |
| `stop_task` | ❌ | No | Terminate a running `agy` task process cleanly |
| `list_files` | ✅ | No | List files and subdirectories inside `workspace_roots` |
| `read_file_snippet` | ✅ | No | Read up to 200 lines of a text file inside `workspace_roots` |
| `search_in_files` | ✅ | No | Fast case-insensitive text search inside `workspace_roots` |
| `git_status_diff` | ✅ | No | Inspect `git status` and bounded `git diff` in <100ms |
| `check_server_health` | ✅ | No | Verify `agy` CLI version, sandbox config & running task count |
| **`sync_handoff_state`** | ❌ | **No (Relay)** | Read or update shared `HANDOFF.md` relay sheet + live git status & recent commits |
| **`write_workspace_file`** | ❌ | **No (Direct)** | Create/overwrite/append UTF-8 files inside `workspace_roots` directly from Gemini (blocks `.git`) |
| **`edit_workspace_file`** | ❌ | **No (Direct)** | Surgical search-and-replace edit preserving CRLF/LF line endings with unified diff preview |
| **`run_workspace_test`** | ❌ | **No (Direct)** | Run allowlisted test/lint runners (`pytest`, `unittest`, `ruff`, `mypy`, `go_test`, `cargo_test`, `npm_test`) |

---

## Quick Start (3 Steps)

### 1. Install & Sign In to Official `agy` CLI

```powershell
irm https://antigravity.google/cli/install.ps1 | iex
agy --version
```

### 2. Configure & Start Local Gateway

```powershell
uv sync --extra dev
copy server\config.example.json server\config.json
# Edit server\config.json to set a strong random auth_token and your workspace_roots
uv run pytest -q
uv run python server/gateway.py
```

### 3. Expose HTTPS Tunnel & Connect Gemini

Run `cloudflared tunnel --url http://127.0.0.1:18900` (or a named HTTP/2 Cloudflare Tunnel with `server/watch_cloudflared.py`), then add `https://your-domain.example.com/mcp` in **gemini.google.com → Settings → Connected Apps → Add a custom app**.

---

## Security & Compliance

- **Single-user personal use only**: Do not share or pool your `/mcp` endpoint across multiple users, and never repurpose `agy` as a raw model completion proxy (per Antigravity Terms of Service Section 6).
- **Keep secrets untracked**: Never commit `server/config.json`, `server/oauth_store.json`, or logs.

## License

MIT — see [LICENSE](LICENSE).
