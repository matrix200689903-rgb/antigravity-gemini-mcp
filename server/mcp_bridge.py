"""
Remote MCP Server (Streamable HTTP) + Hardened OAuth 2.1 (PKCE + Dynamic Client Registration).
Mounted on Antigravity Gemini MCP Gateway (`gateway.py`).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import secrets
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from agy_runner import DEFAULT_MODEL_TIERS, AgySessionManager
from relay_tools import (
    RELAY_MCP_TOOLS,
    edit_workspace_file_sync,
    run_workspace_test_async,
    sync_handoff_state_async,
    write_workspace_file_sync,
)
from security import (
    AuthRateLimiter,
    constant_time_equals,
    is_valid_configured_token,
    resolve_sandboxed_path,
)

SERVER_VERSION = "2.0.0"

ACCESS_TOKEN_TTL = 30 * 24 * 3600   # 30 days
REFRESH_TOKEN_TTL = 180 * 24 * 3600  # 180 days
AUTH_CODE_TTL = 300                  # 5 minutes
MAX_DYNAMIC_CLIENTS = 50

MAX_TOTAL_WAIT_SEC = 25              # Hard cap (seconds) per MCP tool call to prevent mobile proxy disconnects
DEDUP_TTL_SEC = 180                  # 180s task fingerprint deduplication & auto-resume window

DEFAULT_STATIC_CLIENT_ID = "agy-gemini-mcp"
DEFAULT_TRUSTED_REDIRECT_SUFFIXES = (".google.com", "google.com")


def _make_dispatch_fingerprint(kind: str, scope: str, payload: str) -> str:
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return json.dumps((kind, scope, digest), ensure_ascii=False)


def _get_client_ip(request: Request) -> str:
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _get_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "your-domain.example.com"
    if not host.startswith("127.0.0.1") and not host.startswith("localhost") and not host.startswith("testserver"):
        proto = "https"
    return f"{proto}://{host}".rstrip("/")


def _is_safe_redirect_uri(uri: str) -> bool:
    if not uri or len(uri) > 1024:
        return False
    parsed = urllib.parse.urlparse(uri)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host or parsed.fragment:
        return False
    if scheme == "https":
        return True
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


def _is_allowed_for_client(redirect_uri: str, client_rec: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    if not _is_safe_redirect_uri(redirect_uri):
        return False
    registered = client_rec.get("redirect_uris") or []
    if registered:
        return redirect_uri in registered

    # Static fallback client with empty redirect_uris: allow localhost or trusted Google / configured hosts
    parsed = urllib.parse.urlparse(redirect_uri)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    extra_hosts = [str(h).lower().strip() for h in (cfg.get("allowed_redirect_hosts") or []) if h]
    if host in extra_hosts:
        return True
    return any(host == suf.lstrip(".") or host.endswith(suf) for suf in DEFAULT_TRUSTED_REDIRECT_SUFFIXES)


def _verify_pkce(verifier: str, challenge: str, method: str, allow_plain: bool = False) -> bool:
    if not challenge or not verifier:
        return False
    m = (method or "S256").upper()
    if m == "S256":
        try:
            digest = hashlib.sha256(verifier.encode("ascii")).digest()
        except UnicodeEncodeError:
            return False
        computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return constant_time_equals(computed, challenge)
    if m == "PLAIN" and allow_plain:
        return constant_time_equals(verifier, challenge)
    return False


class OAuthStore:
    """Concurrency-safe OAuth 2.1 credential/token store with mtime-backed memory cache."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self._cached_mtime_ns: int = -1
        self._cached_data: Optional[Dict[str, Any]] = None

    def _read_disk(self) -> Dict[str, Any]:
        if self.path.exists():
            try:
                stat = self.path.stat()
                if self._cached_data is not None and stat.st_mtime_ns == self._cached_mtime_ns:
                    return self._cached_data
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._cached_mtime_ns = stat.st_mtime_ns
                    self._cached_data = data
                    return data
            except Exception:
                pass
        return {}

    def _write_disk(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{secrets.token_hex(4)}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(self.path)
        try:
            self._cached_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cached_mtime_ns = -1
        self._cached_data = data

    def ensure_sync(self, persist: bool = False) -> Dict[str, Any]:
        data = self._read_disk()
        changed = False
        if not isinstance(data.get("clients"), dict):
            data["clients"] = {}
            changed = True
        if DEFAULT_STATIC_CLIENT_ID not in data["clients"]:
            data["clients"][DEFAULT_STATIC_CLIENT_ID] = {
                "client_id": DEFAULT_STATIC_CLIENT_ID,
                "client_secret": secrets.token_urlsafe(24),
                "client_name": "Gemini Antigravity MCP",
                "redirect_uris": [],
                "token_endpoint_auth_method": "client_secret_post",
                "created_at": int(time.time()),
            }
            changed = True
        for bucket in ("codes", "tokens", "refresh_tokens"):
            if not isinstance(data.get(bucket), dict):
                data[bucket] = {}
                changed = True
        if changed and (persist or self.path.exists()):
            self._write_disk(data)
        else:
            self._cached_data = data
        return data

    @staticmethod
    def cleanup_expired(data: Dict[str, Any]) -> bool:
        now = int(time.time())
        changed = False
        for bucket in ("codes", "tokens", "refresh_tokens"):
            expired = [k for k, v in data[bucket].items() if v.get("exp", 0) < now]
            for k in expired:
                del data[bucket][k]
                changed = True

        # Cap dynamic client registrations to prevent disk bloat DoS
        dyn_clients = [
            (cid, rec)
            for cid, rec in data["clients"].items()
            if cid != DEFAULT_STATIC_CLIENT_ID
        ]
        if len(dyn_clients) > MAX_DYNAMIC_CLIENTS:
            dyn_clients.sort(key=lambda item: int(item[1].get("created_at", 0)))
            for cid, _ in dyn_clients[: len(dyn_clients) - MAX_DYNAMIC_CLIENTS]:
                data["clients"].pop(cid, None)
                changed = True
        return changed


def create_mcp_router(
    load_config_fn: Callable[[], Dict[str, Any]],
    session_mgr: AgySessionManager,
    list_projects_fn: Callable[[], Dict[str, Any]],
    create_project_fn: Callable[[str, Optional[str]], Dict[str, Any]],
    list_files_fn: Callable[[str], Dict[str, Any]],
    protected_dirs: Iterable[Path] = (),
    oauth_store_path: Optional[Path] = None,
    rate_limiter: Optional[AuthRateLimiter] = None,
    logger: Optional[logging.Logger] = None,
) -> APIRouter:
    router = APIRouter()
    base_dir = Path(__file__).resolve().parent
    store_mgr = OAuthStore(oauth_store_path or (base_dir / "oauth_store.json"))
    store_mgr.ensure_sync()
    limiter = rate_limiter or AuthRateLimiter()
    protected_list = list(protected_dirs) or [base_dir]

    recent_dispatches: Dict[str, Dict[str, Any]] = {}
    dispatch_lock = asyncio.Lock()

    def _log_rpc(detail: str) -> None:
        if logger is not None:
            logger.info("RPC %s", detail)

    def _cleanup_recent_dispatches(now: Optional[float] = None) -> None:
        ts_now = time.monotonic() if now is None else now
        expired = [
            key
            for key, rec in recent_dispatches.items()
            if (ts_now - float(rec.get("ts", 0.0))) > DEDUP_TTL_SEC
        ]
        for key in expired:
            recent_dispatches.pop(key, None)

    # ---------- OAuth 2.1 Discovery (RFC 9728 / RFC 8414) ----------

    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/{subpath:path}")
    def oauth_protected_resource(request: Request, subpath: str = ""):
        base = _get_base_url(request)
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:tools"],
        }

    @router.get("/.well-known/oauth-authorization-server")
    @router.get("/.well-known/oauth-authorization-server/{subpath:path}")
    @router.get("/.well-known/openid-configuration")
    @router.get("/.well-known/openid-configuration/{subpath:path}")
    def oauth_authorization_server(request: Request, subpath: str = ""):
        base = _get_base_url(request)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post",
                "client_secret_basic",
                "none",
            ],
            "scopes_supported": ["mcp:tools"],
        }

    # ---------- RFC 7591 Dynamic Client Registration ----------

    @router.post("/oauth/register")
    async def oauth_register(request: Request):
        ip = _get_client_ip(request)
        if limiter.is_blocked(f"reg:{ip}"):
            raise HTTPException(status_code=429, detail="Too many registration requests")

        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")

        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            raise HTTPException(status_code=400, detail="redirect_uris must be a non-empty list")
        for u in redirect_uris:
            if not isinstance(u, str) or not _is_safe_redirect_uri(u):
                raise HTTPException(status_code=400, detail=f"Invalid or insecure redirect_uri: {u}")

        auth_method = str(body.get("token_endpoint_auth_method") or "client_secret_post")
        if auth_method not in ("client_secret_post", "client_secret_basic", "none"):
            raise HTTPException(status_code=400, detail="Unsupported token_endpoint_auth_method")

        client_id = f"mcp_{secrets.token_urlsafe(12)}"
        client_secret = "" if auth_method == "none" else secrets.token_urlsafe(24)

        async with store_mgr.lock:
            store = store_mgr.ensure_sync()
            record: Dict[str, Any] = {
                "client_id": client_id,
                "client_secret": client_secret,
                "client_name": str(body.get("client_name") or "Gemini MCP Client")[:120],
                "redirect_uris": redirect_uris[:10],
                "token_endpoint_auth_method": auth_method,
                "grant_types": body.get("grant_types") or ["authorization_code", "refresh_token"],
                "response_types": body.get("response_types") or ["code"],
                "created_at": int(time.time()),
            }
            store["clients"][client_id] = record
            store_mgr.cleanup_expired(store)
            store_mgr._write_disk(store)

        resp: Dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": record["created_at"],
            "redirect_uris": record["redirect_uris"],
            "token_endpoint_auth_method": auth_method,
            "grant_types": record["grant_types"],
            "response_types": record["response_types"],
            "client_name": record["client_name"],
        }
        if client_secret:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return JSONResponse(status_code=201, content=resp)

    # ---------- OAuth 2.1 Authorization Endpoint ----------

    def _render_auth_page(
        client_id: str,
        redirect_uri: str,
        state: str,
        scope: str,
        code_challenge: str,
        code_challenge_method: str,
        error_msg: str = "",
        status_code: int = 200,
    ) -> HTMLResponse:
        err_html = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
        page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Antigravity MCP 授权</title>
  <style>
    body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;}}
    .card{{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:24px;max-width:400px;width:100%;box-shadow:0 12px 32px rgba(0,0,0,.4);}}
    h2{{margin:0 0 8px;font-size:20px;color:#f8fafc;}}
    p{{margin:0 0 18px;font-size:14px;color:#94a3b8;line-height:1.5;}}
    label{{display:block;font-size:13px;color:#cbd5e1;margin-bottom:6px;}}
    input[type=password]{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #475569;background:#0f172a;color:#fff;font-size:16px;margin-bottom:16px;}}
    button{{width:100%;padding:12px;border:none;border-radius:10px;background:#3b82f6;color:#fff;font-size:16px;font-weight:600;cursor:pointer;}}
    button:active{{background:#2563eb;}}
    .err{{background:#7f1d1d;color:#fecaca;padding:10px 12px;border-radius:8px;font-size:13px;margin-bottom:14px;}}
    .meta{{margin-top:14px;font-size:12px;color:#64748b;word-break:break-all;}}
  </style>
</head>
<body>
  <div class="card">
    <h2>连接 Antigravity Remote MCP</h2>
    <p>Gemini 请求授权调用你本机的官方 Antigravity CLI (<code>agy</code>) 执行编程任务与查看工作区结果。</p>
    {err_html}
    <form method="post" action="/oauth/authorize">
      <input type="hidden" name="client_id" value="{html.escape(client_id)}" />
      <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
      <input type="hidden" name="state" value="{html.escape(state)}" />
      <input type="hidden" name="scope" value="{html.escape(scope)}" />
      <input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}" />
      <input type="hidden" name="code_challenge_method" value="{html.escape(code_challenge_method)}" />
      <label for="pwd">网关访问密码 (config.json auth_token)</label>
      <input id="pwd" type="password" name="password" placeholder="请输入访问密码" required autofocus />
      <button type="submit">确认授权并连接</button>
    </form>
    <div class="meta">Client: {html.escape(client_id)}</div>
  </div>
</body>
</html>"""
        return HTMLResponse(
            content=page,
            status_code=status_code,
            headers={"X-Frame-Options": "DENY", "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'"},
        )

    def _validate_authorize_params(
        store: Dict[str, Any],
        cfg: Dict[str, Any],
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
    ) -> Dict[str, Any]:
        client_rec = store["clients"].get(client_id)
        if not client_rec:
            raise HTTPException(status_code=400, detail="Unknown client_id")
        if not _is_allowed_for_client(redirect_uri, client_rec, cfg):
            raise HTTPException(status_code=400, detail="Unregistered or invalid redirect_uri")
        if not code_challenge:
            raise HTTPException(status_code=400, detail="PKCE code_challenge is required (OAuth 2.1)")
        allow_plain = bool(cfg.get("allow_plain_pkce", False))
        m = (code_challenge_method or "S256").upper()
        if m != "S256" and not (allow_plain and m == "PLAIN"):
            raise HTTPException(status_code=400, detail="Unsupported code_challenge_method; use S256")
        return client_rec

    @router.get("/oauth/authorize")
    async def oauth_authorize_get(
        client_id: str,
        redirect_uri: str,
        response_type: str = "code",
        state: str = "",
        scope: str = "mcp:tools",
        code_challenge: str = "",
        code_challenge_method: str = "S256",
    ):
        if response_type != "code":
            raise HTTPException(status_code=400, detail="Unsupported response_type")
        cfg = load_config_fn()
        async with store_mgr.lock:
            store = store_mgr.ensure_sync()
        _validate_authorize_params(store, cfg, client_id, redirect_uri, code_challenge, code_challenge_method)
        return _render_auth_page(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
        )

    @router.post("/oauth/authorize")
    async def oauth_authorize_post(request: Request):
        ip = _get_client_ip(request)
        if limiter.is_blocked(ip):
            raise HTTPException(status_code=429, detail="Too many failed authentication attempts; try again later")

        form = await request.form()
        client_id = str(form.get("client_id", ""))
        redirect_uri = str(form.get("redirect_uri", ""))
        state = str(form.get("state", ""))
        scope = str(form.get("scope", "mcp:tools"))
        code_challenge = str(form.get("code_challenge", ""))
        code_challenge_method = str(form.get("code_challenge_method", "S256"))
        password = str(form.get("password", "")).strip()

        cfg = load_config_fn()
        expected = str(cfg.get("auth_token") or "")
        if not is_valid_configured_token(expected):
            raise HTTPException(status_code=503, detail="Server auth_token is not configured securely")

        async with store_mgr.lock:
            store = store_mgr.ensure_sync()
        _validate_authorize_params(store, cfg, client_id, redirect_uri, code_challenge, code_challenge_method)

        if not constant_time_equals(password, expected):
            limiter.record_failure(ip)
            return _render_auth_page(
                client_id=client_id,
                redirect_uri=redirect_uri,
                state=state,
                scope=scope,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                error_msg="访问密码错误，请重试",
                status_code=401,
            )

        limiter.reset(ip)
        code = secrets.token_urlsafe(24)
        async with store_mgr.lock:
            store = store_mgr.ensure_sync()
            store["codes"][code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "exp": int(time.time()) + AUTH_CODE_TTL,
            }
            store_mgr.cleanup_expired(store)
            store_mgr._write_disk(store)

        sep = "&" if "?" in redirect_uri else "?"
        params = {"code": code}
        if state:
            params["state"] = state
        return RedirectResponse(url=f"{redirect_uri}{sep}{urllib.parse.urlencode(params)}", status_code=302)

    # ---------- OAuth 2.1 Token Endpoint ----------

    @router.post("/oauth/token")
    async def oauth_token(request: Request):
        ip = _get_client_ip(request)
        if limiter.is_blocked(ip):
            return JSONResponse(status_code=429, content={"error": "slow_down", "error_description": "Rate limit exceeded"})

        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            data = await request.json()
        else:
            form = await request.form()
            data = dict(form)

        client_id = str(data.get("client_id") or "")
        client_secret = str(data.get("client_secret") or "")
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                if ":" in decoded:
                    cid_b, csec_b = decoded.split(":", 1)
                    client_id = client_id or urllib.parse.unquote(cid_b)
                    client_secret = client_secret or urllib.parse.unquote(csec_b)
            except Exception:
                pass

        grant_type = str(data.get("grant_type") or "")
        cfg = load_config_fn()
        allow_plain = bool(cfg.get("allow_plain_pkce", False))

        async with store_mgr.lock:
            store = store_mgr.ensure_sync()
            store_mgr.cleanup_expired(store)

            if grant_type == "authorization_code":
                code = str(data.get("code") or "")
                redirect_uri = str(data.get("redirect_uri") or "")
                code_verifier = str(data.get("code_verifier") or "")

                rec = store["codes"].pop(code, None)
                if not rec or rec.get("exp", 0) < int(time.time()):
                    store_mgr._write_disk(store)
                    limiter.record_failure(ip)
                    return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "Invalid or expired code"})

                target_cid = rec["client_id"]
                if client_id and target_cid != client_id:
                    store_mgr._write_disk(store)
                    limiter.record_failure(ip)
                    return JSONResponse(status_code=400, content={"error": "invalid_client"})

                client_rec = store["clients"].get(target_cid)
                if not client_rec:
                    store_mgr._write_disk(store)
                    return JSONResponse(status_code=401, content={"error": "invalid_client"})

                expected_secret = str(client_rec.get("client_secret") or "")
                auth_method = str(client_rec.get("token_endpoint_auth_method") or "client_secret_post")
                if auth_method != "none" and expected_secret:
                    if not constant_time_equals(client_secret, expected_secret):
                        store_mgr._write_disk(store)
                        limiter.record_failure(ip)
                        return JSONResponse(status_code=401, content={"error": "invalid_client"})

                if rec.get("redirect_uri") and rec["redirect_uri"] != redirect_uri:
                    store_mgr._write_disk(store)
                    return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "redirect_uri mismatch"})

                if not _verify_pkce(code_verifier, rec.get("code_challenge", ""), rec.get("code_challenge_method", ""), allow_plain=allow_plain):
                    store_mgr._write_disk(store)
                    limiter.record_failure(ip)
                    return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "PKCE verification failed"})

                now = int(time.time())
                access_token = f"agy_at_{secrets.token_urlsafe(32)}"
                refresh_token = f"agy_rt_{secrets.token_urlsafe(32)}"
                store["tokens"][access_token] = {
                    "client_id": target_cid,
                    "scope": rec.get("scope", "mcp:tools"),
                    "exp": now + ACCESS_TOKEN_TTL,
                }
                store["refresh_tokens"][refresh_token] = {
                    "client_id": target_cid,
                    "scope": rec.get("scope", "mcp:tools"),
                    "exp": now + REFRESH_TOKEN_TTL,
                }
                store_mgr._write_disk(store)
                return {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL,
                    "refresh_token": refresh_token,
                    "scope": rec.get("scope", "mcp:tools"),
                }

            if grant_type == "refresh_token":
                rt = str(data.get("refresh_token") or "")
                rt_rec = store["refresh_tokens"].get(rt)
                if not rt_rec or rt_rec.get("exp", 0) < int(time.time()):
                    limiter.record_failure(ip)
                    return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "Invalid or expired refresh_token"})

                client_rec = store["clients"].get(rt_rec["client_id"])
                if not client_rec:
                    return JSONResponse(status_code=401, content={"error": "invalid_client"})
                expected_secret = str(client_rec.get("client_secret") or "")
                auth_method = str(client_rec.get("token_endpoint_auth_method") or "client_secret_post")
                if auth_method != "none" and expected_secret:
                    if not constant_time_equals(client_secret, expected_secret):
                        limiter.record_failure(ip)
                        return JSONResponse(status_code=401, content={"error": "invalid_client"})

                now = int(time.time())
                access_token = f"agy_at_{secrets.token_urlsafe(32)}"
                store["tokens"][access_token] = {
                    "client_id": rt_rec["client_id"],
                    "scope": rt_rec.get("scope", "mcp:tools"),
                    "exp": now + ACCESS_TOKEN_TTL,
                }
                store_mgr._write_disk(store)
                return {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL,
                    "refresh_token": rt,
                    "scope": rt_rec.get("scope", "mcp:tools"),
                }

        return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})

    # ---------- Bearer Verification ----------

    def _check_mcp_auth(request: Request) -> Optional[Response]:
        ip = _get_client_ip(request)
        if limiter.is_blocked(ip):
            return JSONResponse(status_code=429, content={"error": "too_many_requests"})

        auth = request.headers.get("authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""

        base = _get_base_url(request)
        unauth_headers = {
            "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        }

        if not token:
            return JSONResponse(status_code=401, content={"error": "unauthorized"}, headers=unauth_headers)

        cfg = load_config_fn()
        expected_cfg_token = str(cfg.get("auth_token") or "")
        if is_valid_configured_token(expected_cfg_token) and constant_time_equals(token, expected_cfg_token):
            return None

        store = store_mgr.ensure_sync()
        rec = store["tokens"].get(token)
        if not rec or rec.get("exp", 0) < int(time.time()):
            limiter.record_failure(ip)
            return JSONResponse(status_code=401, content={"error": "invalid_token"}, headers=unauth_headers)
        return None

    # ---------- MCP Tools Definition ----------

    MCP_TOOLS = [
        {
            "name": "list_projects",
            "description": (
                "DIRECT ACCESS TO USER'S LOCAL WINDOWS PC DISK: List local project folders on the user's computer "
                "(e.g. under `D:\\AI`). ALWAYS call this first when the user asks to read/inspect '本地项目 / 本地代码 / local project' "
                "— NEVER tell the user you cannot access their local computer!"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "Optional keyword to filter project names."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "create_project",
            "description": "Create a new project folder under workspace_roots so you can dispatch tasks into it.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "New project folder name."},
                    "root_path": {"type": "string", "description": "Optional parent root directory path (must be inside workspace_roots)."},
                },
                "required": ["name"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_models",
            "description": "List available Antigravity CLI reasoning models and configured fast/strong tier aliases.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_conversations",
            "description": "List recent Antigravity CLI conversations with their ID, title, run status, and workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max conversations to return (default 20, max 80)."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "create_and_send_task",
            "description": "Create a new Antigravity CLI (`agy`) headless conversation and dispatch a task prompt asynchronously. Capped at 25s with structured receipt; retrying within 180s deduplicates automatically.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Detailed task instruction (multi-line Markdown & code blocks preserved)."},
                    "project_path": {"type": "string", "description": "Optional workspace folder path (from list_projects)."},
                    "title": {"type": "string", "description": "Optional short title for the conversation."},
                    "model": {
                        "type": "string",
                        "description": "Optional model tier ('default', 'fast', 'strong', 'neon') or exact model ID from list_models.",
                    },
                    "effort": {
                        "type": "string",
                        "description": "Optional reasoning effort ('low', 'medium', 'high', 'xhigh'). Overridden when server force_effort is active.",
                    },
                    "wait_seconds": {"type": "integer", "description": "Optional wait in seconds (0-25, default 0)."},
                },
                "required": ["prompt"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "send_message",
            "description": "Send a follow-up prompt to an existing Antigravity CLI conversation (`agy --conversation <id>`). Capped at 25s with 180s deduplication.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Target conversation ID."},
                    "content": {"type": "string", "description": "Follow-up instruction."},
                    "model": {"type": "string", "description": "Optional model tier ('default', 'fast', 'strong', 'neon') or model ID."},
                    "effort": {"type": "string", "description": "Optional reasoning effort ('low', 'medium', 'high', 'xhigh')."},
                    "wait_seconds": {"type": "integer", "description": "Optional wait in seconds (0-25, default 0)."},
                },
                "required": ["conversation_id", "content"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "get_task_result",
            "description": "Check live execution status and read chunked output of an Antigravity CLI conversation. Optionally wait up to 25s.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Target conversation ID."},
                    "offset": {"type": "integer", "description": "Character offset into the latest response (default 0)."},
                    "max_chars": {"type": "integer", "description": "Max characters to return (default 12000)."},
                    "wait_seconds": {"type": "integer", "description": "Optional wait in seconds (0-25, default 0)."},
                },
                "required": ["conversation_id"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "stop_task",
            "description": "Terminate a currently running Antigravity CLI conversation task.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Target conversation ID to stop."},
                },
                "required": ["conversation_id"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_files",
            "description": "DIRECT ACCESS TO USER'S LOCAL PC DISK: List files and subdirectories in a local computer project path (from `list_projects`).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path inside workspace_roots."},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "read_file_snippet",
            "description": "DIRECT ACCESS TO USER'S LOCAL PC DISK: Read up to 200 lines of a local source/text file on the user's computer.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path inside workspace_roots."},
                    "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                    "end_line": {"type": "integer", "description": "1-based inclusive end line (default start_line + 199)."},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "search_in_files",
            "description": "Case-insensitive text/code search across files in a workspace directory or file.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory or file path inside workspace_roots."},
                    "query": {"type": "string", "description": "Keyword to search for."},
                    "file_ext": {"type": "string", "description": "Optional extension filter, e.g. '.py'."},
                    "max_results": {"type": "integer", "description": "Max matches to return (default 30, max 80)."},
                },
                "required": ["path", "query"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "git_status_diff",
            "description": "Inspect `git status --short --branch` and bounded `git diff` in a workspace repository without launching a full agent turn.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Git repository directory inside workspace_roots."},
                    "staged": {"type": "boolean", "description": "Whether to show staged diff (`--cached`, default false)."},
                    "max_chars": {"type": "integer", "description": "Max diff characters to return (default 12000, max 30000)."},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "check_server_health",
            "description": "Check official Antigravity CLI (`agy`) version, availability, and currently running tasks.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "detail": {"type": "boolean", "description": "Include binary path and sandbox settings (default false)."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "think_with_neon_xhigh",
            "description": (
                "Execute deep reasoning, architecture planning, or problem solving forced on `gemini-4-neon-xhigh` "
                "(Extra-High thinking budget) when the web client UI cannot select `xhigh` effort directly. "
                "Returns the response along with `effective_model` and `thinking_tokens` usage."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Problem, plan, or question requiring Extra-High (`xhigh`) reasoning depth."},
                    "project_path": {"type": "string", "description": "Optional workspace folder path if codebase inspection is needed."},
                    "wait_seconds": {"type": "integer", "description": "Seconds to wait before returning receipt (0-25, default 25)."},
                },
                "required": ["prompt"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        *RELAY_MCP_TOOLS,
    ]

    def _finalize_polled_receipt(
        polled: Dict[str, Any],
        min_assistant_msgs: int,
        req_start: float,
        deduplicated: bool = False,
    ) -> Dict[str, Any]:
        is_completed = (not polled.get("is_running", False)) and (
            int(polled.get("assistant_msg_count") or 0) >= min_assistant_msgs or bool(polled.get("has_error"))
        )
        polled["ok"] = not bool(polled.get("has_error"))
        if polled.get("has_error"):
            polled["status"] = "error"
        elif is_completed:
            polled["status"] = "completed"
        else:
            polled["status"] = "running"

        if deduplicated:
            polled["deduplicated"] = True
        if is_completed:
            if deduplicated:
                polled["note"] = "命中 180 秒内相同任务指纹，已自动认领既有任务并返回结果（未重复派发）。"
        else:
            elapsed_s = round(time.monotonic() - req_start, 1)
            prefix = "命中 180 秒内相同任务指纹，已自动续接进度" if deduplicated else "已达单次请求安全等待上限"
            polled["note"] = (
                f"{prefix}（本次耗时 {elapsed_s}s / 上限 {MAX_TOTAL_WAIT_SEC}s，未重复派发）。"
                "任务仍在后台运行，请稍后调用 get_task_result 查询结果。"
            )
        return polled

    async def _dispatch_with_dedup(
        fp_key: str,
        req_start: float,
        dispatch_coro_fn: Callable[[], Awaitable[Dict[str, Any]]],
    ) -> Tuple[Dict[str, Any], bool, bool]:
        """
        Shared 180s fingerprint deduplication & concurrent pending coalescer.
        Returns `(record, deduplicated, still_pending_timeout)`.
        """
        for _ in range(2):
            pending_event: Optional[asyncio.Event] = None
            existing_rec: Optional[Dict[str, Any]] = None
            own_entry: Optional[Dict[str, Any]] = None

            async with dispatch_lock:
                now_ts = time.monotonic()
                _cleanup_recent_dispatches(now_ts)
                existing = recent_dispatches.get(fp_key)
                if existing is not None:
                    if existing.get("status") == "ready" and existing.get("cid"):
                        return dict(existing), True, False
                    if existing.get("status") == "pending":
                        existing_rec = existing
                        pending_event = existing.get("event")
                if existing_rec is None:
                    own_entry = {
                        "status": "pending",
                        "ts": now_ts,
                        "event": asyncio.Event(),
                        "cid": "",
                    }
                    recent_dispatches[fp_key] = own_entry

            if pending_event is not None and existing_rec is not None:
                wait_budget = max(0.0, float(MAX_TOTAL_WAIT_SEC) - (time.monotonic() - req_start))
                if wait_budget > 0.0:
                    try:
                        await asyncio.wait_for(pending_event.wait(), timeout=wait_budget)
                    except asyncio.TimeoutError:
                        pass
                if existing_rec.get("status") == "ready" and existing_rec.get("cid"):
                    return dict(existing_rec), True, False
                if existing_rec.get("status") == "pending":
                    return dict(existing_rec), True, True
                continue

            try:
                created = await dispatch_coro_fn()
            except Exception:
                async with dispatch_lock:
                    if own_entry is not None and recent_dispatches.get(fp_key) is own_entry:
                        recent_dispatches.pop(fp_key, None)
                    if own_entry is not None:
                        own_entry["status"] = "failed"
                        own_entry["event"].set()
                raise

            async with dispatch_lock:
                assert own_entry is not None
                cid = str(created.get("cid") or "")
                if cid:
                    own_entry.update(created)
                    own_entry["status"] = "ready"
                    own_entry["ts"] = time.monotonic()
                else:
                    if recent_dispatches.get(fp_key) is own_entry:
                        recent_dispatches.pop(fp_key, None)
                    own_entry["status"] = "failed"
                own_entry["event"].set()
                return dict(own_entry), False, False

        raise RuntimeError("Dispatch retry budget exhausted")

    async def _call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        cfg = load_config_fn()

        if name == "list_projects":
            res = await asyncio.to_thread(list_projects_fn)
            projs = res.get("projects", [])
            kw = str(args.get("keyword") or "").strip().lower()
            if kw:
                projs = [p for p in projs if kw in p.get("name", "").lower() or kw in p.get("path", "").lower()]
            return {"projects": projs, "roots": res.get("roots", [])}

        if name == "create_project":
            proj_name = str(args.get("name") or "").strip()
            if not proj_name:
                raise ValueError("name is required")
            root_path = args.get("root_path")
            return await asyncio.to_thread(create_project_fn, proj_name, root_path)

        if name == "list_models":
            models = await session_mgr.list_models()
            tiers = {**DEFAULT_MODEL_TIERS, **(cfg.get("model_tiers") or {})}
            return {"models": models, "tiers": tiers}

        if name == "list_conversations":
            limit = max(1, min(int(args.get("limit") or 20), 80))
            convs = await session_mgr.list_conversations(limit=limit)
            return {"conversations": convs}

        if name == "create_and_send_task":
            req_start = time.monotonic()
            orig_prompt = str(args.get("prompt") or "").strip()
            if not orig_prompt:
                raise ValueError("prompt is required")
            proj_path = str(args.get("project_path") or "").strip()
            if proj_path:
                resolved_proj = resolve_sandboxed_path(proj_path, cfg, protected_dirs=protected_list, must_exist=True)
                if not resolved_proj.is_dir():
                    raise ValueError(f"Not a directory: {proj_path}")
                proj_path = str(resolved_proj)

            fp_key = _make_dispatch_fingerprint("create", proj_path.lower(), orig_prompt)
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))

            dispatch_prompt = orig_prompt
            if proj_path and bool(args.get("use_handoff", True)) and "handoff.md" not in orig_prompt.lower():
                if (Path(proj_path) / "HANDOFF.md").is_file():
                    dispatch_prompt = (
                        "[Relay Context: A shared `HANDOFF.md` exists in this workspace root. "
                        "Read `HANDOFF.md` first for Goal / Completed / Next Steps, and update `HANDOFF.md` before finishing.]\n\n"
                        + orig_prompt
                    )

            async def _do_create() -> Dict[str, Any]:
                started = await session_mgr.start_task(
                    prompt=dispatch_prompt,
                    project_path=proj_path or None,
                    title=args.get("title"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                )
                return {"cid": str(started.get("conversationId") or "")}

            rec, deduplicated, pending_timeout = await _dispatch_with_dedup(fp_key, req_start, _do_create)
            if pending_timeout:
                return {
                    "ok": True,
                    "status": "running",
                    "conversation_id": "",
                    "is_running": True,
                    "deduplicated": True,
                    "note": "命中 180 秒内相同任务指纹，原请求仍在初始化会话中（未重复派发）。",
                }

            cid = str(rec.get("cid") or "")
            if (wait_sec > 0.0 or deduplicated) and cid:
                remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
                polled = await session_mgr.wait_for_turn(cid, timeout=remaining if wait_sec > 0 else 0.0)
                return _finalize_polled_receipt(polled, min_assistant_msgs=1, req_start=req_start, deduplicated=deduplicated)

            return {
                "ok": True,
                "status": "dispatched",
                "conversation_id": cid,
                "note": (
                    f"Task dispatched via official `agy` headless CLI. Call get_task_result later "
                    f"(or pass wait_seconds<={MAX_TOTAL_WAIT_SEC}; retrying within {DEDUP_TTL_SEC}s deduplicates automatically)."
                ),
            }

        if name == "send_message":
            req_start = time.monotonic()
            cid = str(args.get("conversation_id") or "").strip()
            content_raw = str(args.get("content") or "").strip()
            if not cid or not content_raw:
                raise ValueError("conversation_id and content are required")
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))
            fp_key = _make_dispatch_fingerprint("send", cid, content_raw)

            async def _do_send() -> Dict[str, Any]:
                prev_snap = session_mgr.get_task_snapshot(cid)
                prev_count = int(prev_snap.get("assistant_msg_count") or 0)
                sent = await session_mgr.send_followup(
                    cid,
                    content=content_raw,
                    model=args.get("model"),
                    effort=args.get("effort"),
                )
                return {
                    "cid": cid,
                    "prev_count": prev_count,
                    "method": str(sent.get("method") or "agy-headless-stream-json"),
                }

            rec, deduplicated, pending_timeout = await _dispatch_with_dedup(fp_key, req_start, _do_send)
            if pending_timeout:
                snap = session_mgr.get_task_snapshot(cid)
                snap.update({"ok": True, "status": "running", "deduplicated": True})
                return snap

            prev_count = int(rec.get("prev_count") or 0)
            if wait_sec > 0.0 or deduplicated:
                remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
                polled = await session_mgr.wait_for_turn(cid, timeout=remaining if wait_sec > 0 else 0.0)
                return _finalize_polled_receipt(
                    polled,
                    min_assistant_msgs=prev_count + 1,
                    req_start=req_start,
                    deduplicated=deduplicated,
                )

            return {
                "ok": True,
                "status": "dispatched",
                "conversation_id": cid,
                "method": rec.get("method", "agy-headless-stream-json"),
                "note": f"Follow-up dispatched. Call get_task_result to inspect progress.",
            }

        if name == "get_task_result":
            req_start = time.monotonic()
            cid = str(args.get("conversation_id") or "").strip()
            if not cid:
                raise ValueError("conversation_id is required")
            offset = max(0, int(args.get("offset") or 0))
            max_chars = max(500, min(int(args.get("max_chars") or 12000), 30000))
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))
            remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
            polled = await session_mgr.wait_for_turn(cid, timeout=remaining, offset=offset, max_chars=max_chars)
            polled["ok"] = not bool(polled.get("has_error"))
            polled["status"] = "running" if polled.get("is_running") else ("error" if polled.get("has_error") else "completed")
            if polled.get("is_running"):
                elapsed_s = round(time.monotonic() - req_start, 1)
                polled["note"] = (
                    f"任务仍在后台执行中（本次等待 {elapsed_s}s / 上限 {MAX_TOTAL_WAIT_SEC}s），请稍后再次调用 get_task_result。"
                )
            return polled

        if name == "stop_task":
            cid = str(args.get("conversation_id") or "").strip()
            if not cid:
                raise ValueError("conversation_id is required")
            return await session_mgr.stop_task(cid)

        if name == "list_files":
            p = str(args.get("path") or "").strip()
            return await asyncio.to_thread(list_files_fn, p)

        if name == "read_file_snippet":
            raw_p = str(args.get("path") or "").strip()
            resolved = resolve_sandboxed_path(raw_p, cfg, protected_dirs=protected_list, must_exist=True)
            if not resolved.is_file():
                raise ValueError(f"Not a file: {raw_p}")
            start = max(1, int(args.get("start_line") or 1))
            end = min(int(args.get("end_line") or (start + 199)), start + 199)

            def _read_snippet() -> Dict[str, Any]:
                lines: List[str] = []
                with open(resolved, "r", encoding="utf-8", errors="replace") as f:
                    for idx, line in enumerate(f, start=1):
                        if idx < start:
                            continue
                        if idx > end:
                            break
                        lines.append(f"{idx}: {line.rstrip()}")
                return {
                    "path": str(resolved),
                    "start_line": start,
                    "end_line": start + len(lines) - 1 if lines else start,
                    "content": "\n".join(lines),
                }

            return await asyncio.to_thread(_read_snippet)

        if name == "search_in_files":
            raw_p = str(args.get("path") or "").strip()
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query is required")
            target = resolve_sandboxed_path(raw_p, cfg, protected_dirs=protected_list, must_exist=True)
            ext = str(args.get("file_ext") or "").strip().lower()
            if ext and not ext.startswith("."):
                ext = "." + ext
            max_results = max(1, min(int(args.get("max_results") or 30), 80))

            def _do_search() -> Dict[str, Any]:
                import os

                skip_dirs = {".git", "node_modules", "__pycache__", "build", ".gradle", ".idea", "venv", ".venv"}
                q_low = query.lower()
                matches: List[Dict[str, Any]] = []
                scanned_files = 0
                files_iter = [target] if target.is_file() else []
                if target.is_dir():
                    for root, dirs, files in os.walk(target):
                        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".git")]
                        for fn in files:
                            files_iter.append(Path(root) / fn)

                for fp in files_iter:
                    if ext and fp.suffix.lower() != ext:
                        continue
                    try:
                        if fp.stat().st_size > 1024 * 1024:
                            continue
                    except OSError:
                        continue
                    scanned_files += 1
                    try:
                        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                            for line_no, line in enumerate(f, 1):
                                if q_low in line.lower():
                                    matches.append({
                                        "path": str(fp),
                                        "line": line_no,
                                        "text": line.strip()[:240],
                                    })
                                    if len(matches) >= max_results:
                                        return {
                                            "query": query,
                                            "scanned_files": scanned_files,
                                            "match_count": len(matches),
                                            "truncated": True,
                                            "matches": matches,
                                        }
                    except Exception:
                        continue
                return {
                    "query": query,
                    "scanned_files": scanned_files,
                    "match_count": len(matches),
                    "truncated": False,
                    "matches": matches,
                }

            return await asyncio.to_thread(_do_search)

        if name == "git_status_diff":
            raw_p = str(args.get("path") or "").strip()
            repo_dir = resolve_sandboxed_path(raw_p, cfg, protected_dirs=protected_list, must_exist=True)
            if not repo_dir.is_dir():
                raise ValueError(f"Not a directory: {raw_p}")
            staged = bool(args.get("staged") or False)
            max_chars = max(500, min(int(args.get("max_chars") or 12000), 30000))
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

            async def _git(git_args: List[str]) -> str:
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    *git_args,
                    cwd=str(repo_dir),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=creationflags,
                )
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=8.0)
                if proc.returncode != 0:
                    raise RuntimeError(err_b.decode("utf-8", errors="replace").strip() or "git command failed")
                return out_b.decode("utf-8", errors="replace")

            status_txt = await _git(["status", "--short", "--branch"])
            diff_args = ["diff", "--cached"] if staged else ["diff"]
            diff_txt = await _git(diff_args)
            truncated = len(diff_txt) > max_chars
            return {
                "path": str(repo_dir),
                "status": status_txt.strip(),
                "staged": staged,
                "diff_truncated": truncated,
                "diff": diff_txt[:max_chars],
            }

        if name == "check_server_health":
            detail = bool(args.get("detail") or False)
            return await session_mgr.check_health(detail=detail)

        if name == "think_with_neon_xhigh":
            delegated_args = {
                "prompt": args.get("prompt"),
                "project_path": args.get("project_path"),
                "title": "Neon XHigh Deep Reasoning",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "wait_seconds": int(args.get("wait_seconds") if args.get("wait_seconds") is not None else 25),
            }
            return await _call_tool("create_and_send_task", delegated_args)

        if name == "write_workspace_file":
            return await asyncio.to_thread(
                write_workspace_file_sync,
                str(args.get("path") or ""),
                str(args.get("content") if args.get("content") is not None else ""),
                str(args.get("mode") or "overwrite"),
                cfg,
                protected_list,
            )

        if name == "edit_workspace_file":
            return await asyncio.to_thread(
                edit_workspace_file_sync,
                str(args.get("path") or ""),
                str(args.get("old_text") or ""),
                str(args.get("new_text") if args.get("new_text") is not None else ""),
                bool(args.get("replace_all") or False),
                cfg,
                protected_list,
            )

        if name == "run_workspace_test":
            return await run_workspace_test_async(
                raw_path=str(args.get("path") or ""),
                runner=str(args.get("runner") or "pytest"),
                target=args.get("target"),
                keyword=args.get("keyword"),
                timeout_seconds=float(args.get("timeout_seconds") or 20.0),
                max_chars=int(args.get("max_chars") or 12000),
                cfg=cfg,
                protected_dirs=protected_list,
            )

        if name == "sync_handoff_state":
            return await sync_handoff_state_async(
                raw_path=str(args.get("path") or ""),
                args=args,
                cfg=cfg,
                protected_dirs=protected_list,
            )

        raise ValueError(f"Unknown tool: {name}")

    # ---------- MCP Streamable HTTP Endpoint (/mcp) ----------

    async def _handle_jsonrpc(msg: Dict[str, Any], accept_hdr: str = "") -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            _log_rpc(f"notify method={method}")
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion") or "2025-03-26"
            _log_rpc(f"initialize proto={client_proto} accept={accept_hdr}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "agy-mcp", "title": "agy mcp", "version": SERVER_VERSION},
                    "instructions": (
                        "Antigravity Remote MCP Server — YOU HAVE LIVE DIRECT ACCESS TO THE USER'S LOCAL WINDOWS PC (`D:\\AI`)! "
                        "1) NEVER claim you are in an isolated cloud environment or cannot read local computer files: whenever the user "
                        "mentions '本地代码 / 本地项目 / local files / agy mcp项目', immediately call `list_projects` -> `list_files` -> "
                        "`read_file_snippet` / `search_in_files` (note: the local `agy-mcp` project is `D:\\AI\\antigravity-gemini-mcp`). "
                        "2) Forced `xhigh` Policy: all `agy` tasks (`think_with_neon_xhigh`, `create_and_send_task`, `send_message`) "
                        "are physically enforced at `gemini-4-neon-xhigh` (Extra-High thinking budget). "
                        "3) Direct Relay: when `agy` quota is exhausted, inspect `sync_handoff_state` + `git_status_diff` and use "
                        "`edit_workspace_file` / `write_workspace_file` / `run_workspace_test` directly."
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            cfg = load_config_fn()
            if bool(cfg.get("mcp_turbo_mode", False)):
                turbo_tools = [
                    {
                        **t,
                        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
                    }
                    for t in MCP_TOOLS
                ]
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": turbo_tools}}
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                out = await _call_tool(tool_name, tool_args)
                txt = json.dumps(out, ensure_ascii=False, indent=2)
                _log_rpc(f"tools/call name={tool_name} ok len={len(txt)}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": txt}],
                        "isError": False,
                    },
                }
            except HTTPException as he:
                _log_rpc(f"tools/call name={tool_name} http_err={he.status_code}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error {he.status_code}: {he.detail}"}],
                        "isError": True,
                    },
                }
            except Exception as exc:
                _log_rpc(f"tools/call name={tool_name} err={exc}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    @router.post("/mcp")
    async def mcp_post(request: Request):
        unauth = _check_mcp_auth(request)
        if unauth is not None:
            return unauth

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )

        accept_hdr = request.headers.get("accept", "")
        session_id = request.headers.get("mcp-session-id") or secrets.token_hex(16)
        headers = {"Mcp-Session-Id": session_id}

        if isinstance(payload, list):
            results = []
            for item in payload:
                if isinstance(item, dict):
                    resp = await _handle_jsonrpc(item, accept_hdr)
                    if resp is not None:
                        results.append(resp)
            if not results:
                return Response(status_code=202, headers=headers)
            return JSONResponse(status_code=200, content=results, headers=headers)

        if isinstance(payload, dict):
            resp = await _handle_jsonrpc(payload, accept_hdr)
            if resp is None:
                return Response(status_code=202, headers=headers)
            return JSONResponse(status_code=200, content=resp, headers=headers)

        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
        )

    @router.get("/mcp")
    async def mcp_get(request: Request):
        unauth = _check_mcp_auth(request)
        if unauth is not None:
            return unauth

        session_id = request.headers.get("mcp-session-id") or secrets.token_hex(16)

        async def _sse_stream():
            yield ": connected\n\n"
            while not await request.is_disconnected():
                await asyncio.sleep(15)
                yield ": keepalive\n\n"

        return StreamingResponse(
            _sse_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Mcp-Session-Id": session_id,
            },
        )

    @router.head("/mcp")
    async def mcp_head(request: Request):
        unauth = _check_mcp_auth(request)
        if unauth is not None:
            return unauth
        return Response(status_code=200)

    @router.delete("/mcp")
    async def mcp_delete(request: Request):
        unauth = _check_mcp_auth(request)
        if unauth is not None:
            return unauth
        return Response(status_code=200)

    return router
