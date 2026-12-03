"""
Antigravity Gemini MCP Local Gateway (v2.0.0)
- 100% compliant with Google Antigravity December 2026 Terms of Service (Section 6):
  delegates tasks solely through the unmodified official `agy` CLI in headless mode (`agy -p --output-format stream-json`).
- Hardened local & remote access: loopback-only default bind, OAuth 2.1 + PKCE, brute-force rate limiting,
  and strict `workspace_roots` filesystem sandboxing.
"""
from __future__ import annotations

import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agy_runner import AgySessionManager
from mcp_bridge import SERVER_VERSION, create_mcp_router
from security import (
    AuthRateLimiter,
    constant_time_equals,
    is_valid_configured_token,
    resolve_sandboxed_path,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"


class CreateProjectReq(BaseModel):
    name: str
    root_path: Optional[str] = None


class CreateConversationReq(BaseModel):
    prompt: str
    title: Optional[str] = None
    model: Optional[str] = None
    project_path: Optional[str] = None


class SendMessageReq(BaseModel):
    content: str
    model: Optional[str] = None


def _build_logger(log_path: Path) -> logging.Logger:
    logger_name = f"agy_mcp_gateway.{abs(hash(str(log_path)))}"
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
    return logger


def create_gateway_app(
    config_path: Optional[Path] = None,
    state_dir: Optional[Path] = None,
) -> FastAPI:
    cfg_file = (config_path or DEFAULT_CONFIG_PATH).resolve()
    runtime_dir = (state_dir or cfg_file.parent).resolve()
    protected_dirs = [BASE_DIR.resolve(), runtime_dir]

    def load_config() -> Dict[str, Any]:
        if not cfg_file.exists():
            return {}
        with open(cfg_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}

    init_cfg = load_config()
    cors_origins = init_cfg.get("cors_origins") or ["https://gemini.google.com"]
    logger = _build_logger(runtime_dir / "mcp_debug.log")
    rate_limiter = AuthRateLimiter(
        max_failures=int(init_cfg.get("max_auth_failures", 10)),
        window_sec=float(init_cfg.get("auth_lockout_seconds", 600.0)),
    )
    session_mgr = AgySessionManager(load_config_fn=load_config, scratch_dir=runtime_dir / "scratch")

    app = FastAPI(title="Antigravity Gemini MCP Gateway", version=SERVER_VERSION)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "HEAD", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Auth-Token", "Mcp-Session-Id", "Accept"],
        expose_headers=["WWW-Authenticate", "Mcp-Session-Id"],
    )

    @app.middleware("http")
    async def _mcp_audit_logger(request: Request, call_next):
        path = request.url.path
        resp = await call_next(request)
        if path.startswith("/mcp") or path.startswith("/.well-known") or path.startswith("/oauth"):
            ua = (request.headers.get("user-agent") or "")[:80]
            has_auth = "yes" if request.headers.get("authorization") else "no"
            logger.info("%s %s -> %s | auth=%s | ua=%s", request.method, path, resp.status_code, has_auth, ua)
        return resp

    def _client_ip(request: Request) -> str:
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return request.client.host if request.client and request.client.host else "unknown"

    def verify_token(
        request: Request,
        x_auth_token: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ) -> None:
        ip = _client_ip(request)
        if rate_limiter.is_blocked(ip):
            raise HTTPException(status_code=429, detail="认证失败次数过多，请稍后再试")

        expected = str(load_config().get("auth_token") or "")
        if not is_valid_configured_token(expected):
            raise HTTPException(status_code=503, detail="网关未配置高强度 auth_token，已拒绝访问")

        bearer = ""
        if authorization and authorization.lower().startswith("bearer "):
            bearer = authorization[7:].strip()
        provided = x_auth_token or bearer

        if not constant_time_equals(provided, expected):
            rate_limiter.record_failure(ip)
            raise HTTPException(status_code=401, detail="访问密码错误（仅支持请求头认证，不支持 URL 参数传密）")

        rate_limiter.reset(ip)

    def _sandbox_http(raw_path: str, must_exist: bool = True, for_write: bool = False) -> Path:
        try:
            return resolve_sandboxed_path(
                raw_path,
                load_config(),
                protected_dirs=protected_dirs,
                must_exist=must_exist,
                for_write=for_write,
            )
        except PermissionError as pe:
            raise HTTPException(status_code=403, detail=str(pe))
        except FileNotFoundError as fnf:
            raise HTTPException(status_code=404, detail=str(fnf))
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

    def _discover_projects() -> Dict[str, Any]:
        cfg = load_config()
        roots = [str(r) for r in (cfg.get("workspace_roots") or []) if r]
        projects: List[Dict[str, Any]] = []
        seen = set()

        for root in roots:
            rp = Path(root)
            if not rp.exists() or not rp.is_dir():
                continue
            try:
                for child in rp.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        resolved = child.resolve()
                        if any(resolved == d or d in resolved.parents for d in protected_dirs):
                            continue
                        low = str(resolved).lower()
                        if low in seen:
                            continue
                        seen.add(low)
                        projects.append({
                            "name": resolved.name or str(resolved),
                            "path": str(resolved),
                            "mtime": int(resolved.stat().st_mtime),
                        })
            except OSError:
                continue

        projects.sort(key=lambda x: x["mtime"], reverse=True)
        return {"projects": projects, "roots": roots}

    def _create_project_impl(name: str, root_path: Optional[str] = None) -> Dict[str, Any]:
        clean_name = (name or "").strip().replace("/", "_").replace("\\", "_")
        if not clean_name or clean_name in (".", "..") or clean_name.startswith("."):
            raise HTTPException(status_code=400, detail="项目名称不合法")

        cfg = load_config()
        roots = [str(r) for r in (cfg.get("workspace_roots") or []) if r]
        chosen_root = (root_path or "").strip() or (roots[0] if roots else "")
        if not chosen_root:
            raise HTTPException(status_code=400, detail="未配置 workspace_roots")

        resolved_root = _sandbox_http(chosen_root, must_exist=True, for_write=True)
        if not resolved_root.is_dir():
            raise HTTPException(status_code=400, detail="父目录不存在或不是文件夹")

        target = _sandbox_http(str(resolved_root / clean_name), must_exist=False, for_write=True)
        target.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "name": clean_name, "path": str(target)}

    def _list_files_impl(path: str) -> Dict[str, Any]:
        resolved = _sandbox_http(path, must_exist=True)
        if not resolved.is_dir():
            raise HTTPException(status_code=404, detail="目录不存在")

        cfg = load_config()
        parent_str = ""
        if resolved.parent != resolved:
            try:
                resolve_sandboxed_path(str(resolved.parent), cfg, protected_dirs=protected_dirs, must_exist=True)
                parent_str = str(resolved.parent)
            except Exception:
                parent_str = ""

        try:
            children = sorted(resolved.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except PermissionError:
            raise HTTPException(status_code=403, detail="无权访问该目录")

        entries = []
        for child in children:
            if child.name.startswith(".") or child.name in ("$RECYCLE.BIN", "System Volume Information"):
                continue
            try:
                c_res = child.resolve()
                # Hide secret/runtime state files from directory listings
                try:
                    resolve_sandboxed_path(str(c_res), cfg, protected_dirs=protected_dirs, must_exist=True, for_write=False)
                except PermissionError:
                    continue
                size = c_res.stat().st_size if c_res.is_file() else 0
                entries.append({
                    "name": child.name,
                    "path": str(c_res),
                    "isDir": c_res.is_dir(),
                    "size": size,
                })
            except OSError:
                continue
        return {"path": str(resolved), "parent": parent_str, "entries": entries[:300]}

    # ---------- REST API Routes (Android Companion Compatible) ----------

    @app.get("/api/ping")
    async def ping(_: None = Depends(verify_token)):
        health = await session_mgr.check_health(detail=False)
        return {
            "ok": health["ok"],
            "engine": "agy-cli-headless",
            "version": health.get("agy_version") or "unknown",
            "serverTime": int(time.time()),
        }

    @app.get("/api/models")
    async def list_models(_: None = Depends(verify_token)):
        models = await session_mgr.list_models()
        return {"models": models}

    @app.get("/api/projects")
    def list_projects(_: None = Depends(verify_token)):
        return _discover_projects()

    @app.post("/api/projects")
    def create_project(req: CreateProjectReq, _: None = Depends(verify_token)):
        return _create_project_impl(req.name, req.root_path)

    @app.get("/api/conversations")
    async def list_conversations(_: None = Depends(verify_token)):
        convs = await session_mgr.list_conversations(limit=80)
        return {"conversations": convs}

    @app.post("/api/conversations")
    async def create_conversation(req: CreateConversationReq, _: None = Depends(verify_token)):
        prompt = (req.prompt or "").strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="指令内容不能为空")

        target_project = (req.project_path or "").strip()
        if target_project:
            resolved_proj = _sandbox_http(target_project, must_exist=True)
            if not resolved_proj.is_dir():
                raise HTTPException(status_code=400, detail="目标项目路径不是有效目录")
            target_project = str(resolved_proj)

        try:
            return await session_mgr.start_task(
                prompt=prompt,
                project_path=target_project or None,
                title=req.title,
                model=req.model,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/api/health")
    async def get_server_health(detail: bool = False, _: None = Depends(verify_token)):
        return await session_mgr.check_health(detail=detail)

    @app.post("/api/conversations/{cid}/stop")
    async def stop_conversation(cid: str, _: None = Depends(verify_token)):
        return await session_mgr.stop_task(cid)

    @app.get("/api/conversations/{cid}/messages")
    def get_conversation_messages(cid: str, _: None = Depends(verify_token)):
        return session_mgr.get_conversation_messages(cid)

    @app.post("/api/conversations/{cid}/messages")
    async def send_message(cid: str, req: SendMessageReq, _: None = Depends(verify_token)):
        try:
            return await session_mgr.send_followup(cid, content=req.content, model=req.model)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except RuntimeError as re_err:
            raise HTTPException(status_code=409, detail=str(re_err))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/upload")
    async def upload_file(
        file: UploadFile = File(...),
        project_path: Optional[str] = Form(default=None),
        target_dir: Optional[str] = Form(default=None),
        _: None = Depends(verify_token),
    ):
        cfg = load_config()
        roots = [str(r) for r in (cfg.get("workspace_roots") or []) if r]
        max_bytes = int(cfg.get("max_upload_mb", 100)) * 1024 * 1024

        if target_dir and target_dir.strip():
            upload_dir = _sandbox_http(target_dir.strip(), must_exist=True, for_write=True)
        else:
            chosen_base = (project_path or "").strip() or (roots[0] if roots else "")
            if not chosen_base:
                raise HTTPException(status_code=400, detail="未配置 workspace_roots")
            base_dir_res = _sandbox_http(chosen_base, must_exist=True, for_write=True)
            upload_dir = _sandbox_http(str(base_dir_res / "_mobile_uploads"), must_exist=False, for_write=True)

        upload_dir.mkdir(parents=True, exist_ok=True)
        safe_name = os.path.basename(file.filename or f"upload_{int(time.time())}")
        target = _sandbox_http(str(upload_dir / safe_name), must_exist=False, for_write=True)
        if target.exists():
            stem, suffix = os.path.splitext(safe_name)
            target = _sandbox_http(str(upload_dir / f"{stem}_{int(time.time())}{suffix}"), must_exist=False, for_write=True)

        data_written = 0
        with open(target, "wb") as f:
            while True:
                chunk = await file.read(1024 * 256)
                if not chunk:
                    break
                data_written += len(chunk)
                if data_written > max_bytes:
                    f.close()
                    target.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="上传文件超出大小限制")
                f.write(chunk)

        return {
            "ok": True,
            "filename": target.name,
            "path": str(target),
            "size": data_written,
        }

    @app.get("/api/drives")
    def list_drives(_: None = Depends(verify_token)):
        cfg = load_config()
        shortcuts: List[Dict[str, str]] = []
        for idx, r in enumerate(cfg.get("workspace_roots") or []):
            p = Path(r)
            if p.exists() and p.is_dir():
                label = f"📁 Workspace #{idx + 1} ({p.name or str(p)})"
                shortcuts.append({"name": label, "path": str(p.resolve())})
        return {"shortcuts": shortcuts}

    @app.get("/api/files")
    def list_files(path: str = Query(...), _: None = Depends(verify_token)):
        return _list_files_impl(path)

    @app.get("/api/files/download")
    def download_file(path: str = Query(...), _: None = Depends(verify_token)):
        resolved = _sandbox_http(path, must_exist=True)
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(path=str(resolved), filename=resolved.name)

    app.include_router(
        create_mcp_router(
            load_config_fn=load_config,
            session_mgr=session_mgr,
            list_projects_fn=_discover_projects,
            create_project_fn=_create_project_impl,
            list_files_fn=_list_files_impl,
            protected_dirs=protected_dirs,
            oauth_store_path=runtime_dir / "oauth_store.json",
            rate_limiter=rate_limiter,
            logger=logger,
        )
    )

    return app


app = create_gateway_app()


if __name__ == "__main__":
    import sys

    try:
        with open(BASE_DIR / "gateway.pid", "w", encoding="utf-8") as pf:
            pf.write(str(os.getpid()))
    except OSError:
        pass
    if sys.stdout is None or sys.stderr is None:
        log_f = open(BASE_DIR / "gateway.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_f
        if sys.stderr is None:
            sys.stderr = log_f

    cfg_main: Dict[str, Any] = {}
    if DEFAULT_CONFIG_PATH.exists():
        with open(DEFAULT_CONFIG_PATH, "r", encoding="utf-8") as cf:
            cfg_main = json.load(cf)

    uvicorn.run(
        app,
        host=str(cfg_main.get("host", "127.0.0.1")),
        port=int(cfg_main.get("port", 18900)),
        log_config=None,
    )
