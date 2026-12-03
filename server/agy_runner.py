"""
Official Antigravity CLI (`agy`) Headless Engine for Antigravity Gemini MCP.

Complies 100% with Section 6 of the Google Antigravity Additional Terms of Service:
- Runs the unmodified `agy` CLI binary in headless mode (`agy -p ... --output-format stream-json`)
- Never scrapes internal `hub_*.json` CSRF tokens, undocumented LanguageServer RPCs, or raw SQLite blobs
- Uses `asyncio.create_subprocess_exec` (no `cmd.exe` shell parsing), preserving multi-line code blocks
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LEGACY_MODEL_PLACEHOLDERS = {"MODEL_PLACEHOLDER_M526", "MODEL_PLACEHOLDER_M318", "MODEL_PLACEHOLDER_M418"}

DEFAULT_MODEL_TIERS: Dict[str, str] = {
    "default": "",
    "fast": "gemini-4-hydrogen-medium",
    "strong": "gemini-4-carbon-high",
    "neon": "gemini-4-neon-high",
}

XHIGH_CAPABLE_FAMILIES = ("gemini-4-neon", "gemini-4-hydrogen")
HIGH_MAX_FAMILIES = ("gemini-4-carbon", "claude-opus-5-5", "claude-sonnet-5-5")
EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>low|medium|high|xhigh)$")
VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}

CONV_ROW_RE = re.compile(
    r"^(?P<id>[0-9a-fA-F-]{8,})\s+"
    r"(?P<size>\d+(?:\.\d+)?\s*[KMGT]?i?B)\s+"
    r"(?P<modified>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(?P<status>\S+)\s+"
    r"(?P<title>.*)$"
)


def resolve_agy_command(cfg: Dict[str, Any]) -> List[str]:
    """Resolves the `agy` executable path and optional prefix args (used by tests)."""
    explicit = str(cfg.get("agy_bin") or os.environ.get("AGY_BIN") or "").strip()
    prefix = [str(x) for x in (cfg.get("agy_prefix_args") or [])]
    if explicit:
        return [explicit, *prefix]

    which_hit = shutil.which("agy") or shutil.which("agy.exe")
    if which_hit:
        return [which_hit, *prefix]

    local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    win_default = Path(local_app_data) / "agy" / "bin" / "agy.exe"
    if win_default.exists():
        return [str(win_default), *prefix]

    raise FileNotFoundError(
        "Official `agy` CLI not found. Install via `irm https://antigravity.google/cli/install.ps1 | iex` "
        "or set `agy_bin` in server/config.json."
    )


def apply_effort_to_model(model_slug: str, effort: Optional[str]) -> str:
    clean_effort = (effort or "").strip().lower()
    if not clean_effort:
        return model_slug
    if clean_effort not in VALID_EFFORTS:
        raise ValueError(f"Unsupported effort '{effort}'; expected low, medium, high, or xhigh")
    if clean_effort == "max":
        clean_effort = "xhigh"

    if not model_slug:
        return f"gemini-4-neon-{clean_effort}" if clean_effort == "xhigh" else ""

    m = EFFORT_SUFFIX_RE.match(model_slug)
    base = m.group("base") if m else model_slug

    if base in XHIGH_CAPABLE_FAMILIES:
        return f"{base}-{clean_effort}"
    if base in HIGH_MAX_FAMILIES:
        capped = "high" if clean_effort == "xhigh" else clean_effort
        return f"{base}-{capped}"
    return model_slug


def resolve_model_arg(
    model: Optional[str],
    cfg: Dict[str, Any],
    effort: Optional[str] = None,
) -> str:
    raw = (model or "").strip()
    tiers = {**DEFAULT_MODEL_TIERS, **(cfg.get("model_tiers") or {})}

    if not raw or raw.lower() == "default":
        cand = str(tiers.get("default") or cfg.get("default_model") or "").strip()
        raw = "" if cand in LEGACY_MODEL_PLACEHOLDERS else cand
    elif raw.lower() in tiers:
        raw = str(tiers[raw.lower()] or "").strip()

    if raw in LEGACY_MODEL_PLACEHOLDERS:
        raw = ""
    if raw.startswith("-"):
        raise ValueError(f"Invalid model identifier: {raw}")

    forced = str(cfg.get("force_effort") or "").strip()
    effective_effort = forced or (effort or "").strip() or str(cfg.get("default_effort") or "").strip()
    if effective_effort:
        raw = apply_effort_to_model(raw, effective_effort)
    return raw


def parse_models_output(raw_stdout: str) -> List[Dict[str, Any]]:
    models: List[Dict[str, Any]] = []
    seen = set()
    for line in (raw_stdout or "").splitlines():
        s = line.strip()
        if not s or s.lower().startswith("fetching ") or s.lower().startswith("available models"):
            continue
        if "\t" in s:
            slug, label = [p.strip() for p in s.split("\t", 1)]
        else:
            slug = label = s
        if not slug or slug in seen:
            continue
        seen.add(slug)
        models.append({
            "id": slug,
            "name": label or slug,
            "shortName": label or slug,
            "quota": 100,
        })
    return models


def parse_conversations_list_output(raw_stdout: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for line in (raw_stdout or "").splitlines():
        s = line.strip()
        if not s:
            continue
        m = CONV_ROW_RE.match(s)
        if not m:
            continue
        raw_status = m.group("status").lower()
        is_active = raw_status in ("active", "running")
        title = m.group("title").strip()
        if title == "(untitled)":
            title = "未命名会话"
        items.append({
            "id": m.group("id"),
            "title": title,
            "status": "RUNNING" if is_active else "IDLE",
            "size": m.group("size"),
            "lastModifiedTime": m.group("modified"),
            "stepCount": 0,
            "workspacePath": "",
            "workspaceName": "",
            "isLive": is_active,
        })
    return items


@dataclass
class TurnMessage:
    role: str
    content: str = ""
    thinking: str = ""
    tools: List[str] = field(default_factory=list)
    status: str = "DONE"
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))


@dataclass
class SessionState:
    conversation_id: str
    title: str = ""
    workspace: str = ""
    model: str = ""
    is_running: bool = False
    has_error: bool = False
    raw_status: str = "IDLE"
    recent_tools: List[str] = field(default_factory=list)
    messages: List[TurnMessage] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    last_updated: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    updated_monotonic: float = field(default_factory=time.monotonic)
    proc: Optional[asyncio.subprocess.Process] = None
    init_event: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


class AgySessionManager:
    """Manages official `agy -p --output-format stream-json` runs and caches CLI queries."""

    def __init__(
        self,
        load_config_fn: Callable[[], Dict[str, Any]],
        scratch_dir: Optional[Path] = None,
        max_sessions: int = 200,
    ) -> None:
        self._load_config = load_config_fn
        default_scratch = Path(os.path.expanduser(r"~\.gemini\antigravity-cli\scratch"))
        self._scratch_dir = scratch_dir or default_scratch
        self._max_sessions = max_sessions
        self._sessions: "OrderedDict[str, SessionState]" = OrderedDict()
        self._models_cache: tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._convs_cache: tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._version_cache: tuple[float, str] = (0.0, "")

    def _evict_if_needed(self) -> None:
        while len(self._sessions) > self._max_sessions:
            oldest_cid, oldest_state = next(iter(self._sessions.items()))
            if oldest_state.is_running:
                break
            self._sessions.pop(oldest_cid, None)

    def _creation_flags(self) -> int:
        if os.name == "nt":
            return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return 0

    def _build_headless_args(
        self,
        cfg: Dict[str, Any],
        prompt: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> List[str]:
        cmd = resolve_agy_command(cfg)
        args = [*cmd, "-p", prompt, "--output-format", "stream-json"]

        if conversation_id:
            args.extend(["--conversation", conversation_id])

        skip_perms = bool(cfg.get("dangerously_skip_permissions", False))
        mode = str(cfg.get("agent_mode", "auto") or "").strip()
        if mode and not (skip_perms and mode == "auto"):
            args.extend(["--mode", mode])

        if bool(cfg.get("sandbox", True)) and not skip_perms:
            args.append("--sandbox")

        if skip_perms:
            args.append("--dangerously-skip-permissions")

        resolved_model = resolve_model_arg(model, cfg, effort=effort)
        if resolved_model:
            args.extend(["--model", resolved_model])

        return args

    async def _run_short_cli(self, sub_args: List[str], timeout: float = 12.0) -> tuple[int, str, str]:
        cfg = self._load_config()
        cmd = [*resolve_agy_command(cfg), *sub_args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=self._creation_flags(),
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise TimeoutError(f"agy {' '.join(sub_args)} timed out after {timeout}s")
        return (
            proc.returncode or 0,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )

    async def start_task(
        self,
        prompt: str,
        project_path: Optional[str] = None,
        title: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise ValueError("Prompt cannot be empty")

        cfg = self._load_config()
        if project_path and project_path.strip():
            work_dir = Path(project_path.strip()).resolve()
            if not work_dir.exists() or not work_dir.is_dir():
                raise ValueError(f"Workspace directory does not exist: {project_path}")
        else:
            work_dir = self._scratch_dir
            work_dir.mkdir(parents=True, exist_ok=True)

        cmd_args = self._build_headless_args(cfg, prompt=clean_prompt, model=model, effort=effort)
        temp_id = f"pending-{uuid.uuid4().hex[:12]}"
        auto_title = (title or "").strip() or clean_prompt.splitlines()[0][:48]

        state = SessionState(
            conversation_id=temp_id,
            title=auto_title,
            workspace=str(work_dir),
            model=resolve_model_arg(model, cfg, effort=effort),
            is_running=True,
            raw_status="RUNNING",
        )
        state.messages.append(TurnMessage(role="user", content=clean_prompt, status="DONE"))
        assistant_msg = TurnMessage(role="assistant", content="", status="ACTIVE")
        state.messages.append(assistant_msg)

        proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            cwd=str(work_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=self._creation_flags(),
        )
        state.proc = proc
        self._sessions[temp_id] = state
        self._evict_if_needed()

        asyncio.create_task(self._consume_stream(state, assistant_msg, temp_id))

        try:
            await asyncio.wait_for(state.init_event.wait(), timeout=8.0)
        except asyncio.TimeoutError:
            pass

        return {
            "ok": True,
            "conversationId": state.conversation_id,
            "workspace": state.workspace,
        }

    async def send_followup(
        self,
        conversation_id: str,
        content: str,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        clean_content = (content or "").strip()
        if not cid:
            raise ValueError("conversation_id is required")
        if not clean_content:
            raise ValueError("content cannot be empty")

        cfg = self._load_config()
        state = self._sessions.get(cid)
        if state is not None and state.is_running:
            raise RuntimeError(f"Conversation {cid} is still running; wait or call stop_task first")

        if state is None:
            work_dir = self._scratch_dir
            work_dir.mkdir(parents=True, exist_ok=True)
            state = SessionState(
                conversation_id=cid,
                title=clean_content.splitlines()[0][:48],
                workspace=str(work_dir),
            )
            self._sessions[cid] = state
        else:
            work_dir = Path(state.workspace) if state.workspace and os.path.isdir(state.workspace) else self._scratch_dir
            work_dir.mkdir(parents=True, exist_ok=True)

        cmd_args = self._build_headless_args(
            cfg,
            prompt=clean_content,
            model=model,
            effort=effort,
            conversation_id=cid,
        )

        state.is_running = True
        state.has_error = False
        state.raw_status = "RUNNING"
        state.init_event = asyncio.Event()
        state.done_event = asyncio.Event()
        state.messages.append(TurnMessage(role="user", content=clean_content, status="DONE"))
        assistant_msg = TurnMessage(role="assistant", content="", status="ACTIVE")
        state.messages.append(assistant_msg)

        proc = await asyncio.create_subprocess_exec(
            *cmd_args,
            cwd=str(work_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=self._creation_flags(),
        )
        state.proc = proc
        self._sessions.move_to_end(cid)

        asyncio.create_task(self._consume_stream(state, assistant_msg, cid))

        try:
            await asyncio.wait_for(state.init_event.wait(), timeout=6.0)
        except asyncio.TimeoutError:
            pass

        return {"ok": True, "method": "agy-headless-stream-json", "conversationId": state.conversation_id}

    async def _consume_stream(
        self,
        state: SessionState,
        assistant_msg: TurnMessage,
        initial_key: str,
    ) -> None:
        proc = state.proc
        if proc is None or proc.stdout is None:
            state.is_running = False
            state.init_event.set()
            state.done_event.set()
            return

        saw_result = False
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue

                now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                state.last_updated = now_iso
                state.updated_monotonic = time.monotonic()

                etype = evt.get("event")
                if etype == "init":
                    real_cid = str(evt.get("conversation_id") or "").strip()
                    if real_cid and real_cid != state.conversation_id:
                        self._sessions.pop(initial_key, None)
                        state.conversation_id = real_cid
                        self._sessions[real_cid] = state
                    init_obj = evt.get("init") or {}
                    if init_obj.get("cwd") and not state.workspace:
                        state.workspace = str(init_obj["cwd"])
                    if init_obj.get("model"):
                        state.model = str(init_obj["model"])
                    state.init_event.set()

                elif etype == "step_update":
                    su = evt.get("step_update") or {}
                    stype = su.get("step_type", "")
                    if stype == "tool":
                        tname = str(su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "").strip()
                        if tname:
                            assistant_msg.tools.append(tname)
                            state.recent_tools = (state.recent_tools + [tname])[-8:]
                    elif stype == "agent_response":
                        delta = su.get("text_delta") or ""
                        if delta:
                            assistant_msg.content += str(delta)

                elif etype == "result" or ("status" in evt and "response" in evt and etype is None):
                    res_obj = evt.get("result") if etype == "result" else evt
                    if isinstance(res_obj, dict):
                        saw_result = True
                        real_cid = str(res_obj.get("conversation_id") or "").strip()
                        if real_cid and real_cid != state.conversation_id:
                            self._sessions.pop(initial_key, None)
                            state.conversation_id = real_cid
                            self._sessions[real_cid] = state
                        st_val = str(res_obj.get("status") or "SUCCESS").upper()
                        state.raw_status = st_val
                        state.has_error = st_val in ("ERROR", "INVALID")
                        final_resp = res_obj.get("response") or ""
                        err_txt = res_obj.get("error") or ""
                        if final_resp:
                            assistant_msg.content = str(final_resp)
                        elif err_txt and not assistant_msg.content:
                            assistant_msg.content = f"[CLI Error] {err_txt}"
                        assistant_msg.status = "ERROR" if state.has_error else "DONE"
                        if isinstance(res_obj.get("usage"), dict):
                            state.usage = res_obj["usage"]
                    state.init_event.set()

            stderr_txt = ""
            if proc.stderr is not None:
                err_bytes = await proc.stderr.read()
                stderr_txt = err_bytes.decode("utf-8", errors="replace").strip()

            rc = await proc.wait()
            if not saw_result:
                if state.raw_status in ("CANCELED", "INTERRUPTED"):
                    assistant_msg.status = "CANCELED"
                elif rc != 0:
                    state.has_error = True
                    state.raw_status = "ERROR"
                    assistant_msg.status = "ERROR"
                    if stderr_txt and not assistant_msg.content:
                        assistant_msg.content = f"[CLI Error] {stderr_txt}"
                else:
                    state.raw_status = "IDLE"
                    assistant_msg.status = "DONE"
        finally:
            state.is_running = False
            state.proc = None
            state.init_event.set()
            state.done_event.set()

    async def stop_task(self, conversation_id: str) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id is required")

        state = self._sessions.get(cid)
        if state is None or not state.is_running or state.proc is None:
            return {"ok": True, "conversation_id": cid, "status": "IDLE"}

        proc = state.proc
        state.raw_status = "CANCELED"
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass

        await state.done_event.wait()
        return {"ok": True, "conversation_id": cid, "status": state.raw_status}

    def get_task_snapshot(
        self,
        conversation_id: str,
        offset: int = 0,
        max_chars: int = 12000,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        state = self._sessions.get(cid)
        if state is None:
            return {
                "conversation_id": cid,
                "title": "",
                "workspace": "",
                "is_running": False,
                "has_error": False,
                "raw_status": "IDLE",
                "total_steps": 0,
                "assistant_msg_count": 0,
                "last_updated": "",
                "recent_tools": [],
                "usage": {},
                "response_total_chars": 0,
                "offset": offset,
                "has_more": False,
                "latest_response": "",
            }

        assistant_msgs = [m for m in state.messages if m.role == "assistant"]
        latest_content = assistant_msgs[-1].content if assistant_msgs else ""
        total_len = len(latest_content)
        chunk = latest_content[offset : offset + max_chars]
        has_more = (offset + len(chunk)) < total_len

        return {
            "conversation_id": state.conversation_id,
            "title": state.title,
            "workspace": state.workspace,
            "effective_model": state.model,
            "is_running": state.is_running,
            "has_error": state.has_error,
            "raw_status": state.raw_status,
            "total_steps": len(state.messages),
            "assistant_msg_count": len(assistant_msgs),
            "last_updated": state.last_updated,
            "recent_tools": list(state.recent_tools[-5:]),
            "usage": dict(state.usage),
            "response_total_chars": total_len,
            "offset": offset,
            "has_more": has_more,
            "latest_response": chunk,
        }

    async def wait_for_turn(
        self,
        conversation_id: str,
        timeout: float,
        offset: int = 0,
        max_chars: int = 12000,
    ) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        state = self._sessions.get(cid)
        if state is not None and state.is_running and timeout > 0:
            try:
                await asyncio.wait_for(state.done_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
        return self.get_task_snapshot(cid, offset=offset, max_chars=max_chars)

    def get_conversation_messages(self, conversation_id: str) -> Dict[str, Any]:
        cid = (conversation_id or "").strip()
        state = self._sessions.get(cid)
        if state is None:
            return {
                "conversationId": cid,
                "title": "",
                "status": "IDLE",
                "workspace": "",
                "messages": [],
            }
        return {
            "conversationId": state.conversation_id,
            "title": state.title,
            "status": "RUNNING" if state.is_running else state.raw_status,
            "workspace": state.workspace,
            "messages": [
                {
                    "role": m.role,
                    "content": m.content,
                    "thinking": m.thinking,
                    "tools": list(m.tools),
                    "status": m.status,
                    "createdAt": m.created_at,
                }
                for m in state.messages
            ],
        }

    async def list_conversations(self, limit: int = 20) -> List[Dict[str, Any]]:
        capped = max(1, min(int(limit or 20), 80))
        merged: Dict[str, Dict[str, Any]] = {}

        # 1. Live & recently executed in-memory sessions first
        for cid, st in reversed(list(self._sessions.items())):
            merged[cid] = {
                "id": cid,
                "title": st.title or "未命名会话",
                "status": "RUNNING" if st.is_running else st.raw_status,
                "stepCount": len(st.messages),
                "lastModifiedTime": st.last_updated,
                "workspacePath": st.workspace,
                "workspaceName": os.path.basename(st.workspace) if st.workspace else "",
                "isLive": st.is_running,
            }

        # 2. Saved conversations via official `agy conversations list` (5s cache)
        now = time.monotonic()
        cached_ts, cached_rows = self._convs_cache
        if (now - cached_ts) > 5.0:
            try:
                rc, out, _ = await self._run_short_cli(["conversations", "list", "--limit", str(capped)], timeout=10.0)
                if rc == 0:
                    cached_rows = parse_conversations_list_output(out)
                    self._convs_cache = (now, cached_rows)
            except Exception:
                pass

        for item in cached_rows:
            if item["id"] not in merged:
                merged[item["id"]] = item

        return list(merged.values())[:capped]

    async def list_models(self) -> List[Dict[str, Any]]:
        now = time.monotonic()
        cached_ts, cached_models = self._models_cache
        if cached_models and (now - cached_ts) < 60.0:
            return cached_models

        try:
            rc, out, _ = await self._run_short_cli(["models"], timeout=10.0)
            if rc == 0:
                parsed = parse_models_output(out)
                if parsed:
                    self._models_cache = (now, parsed)
                    return parsed
        except Exception:
            pass

        return [
            {"id": "gemini-4-hydrogen-medium", "name": "Gemini 4 Hydrogen (Medium)", "shortName": "Gemini 4 Hydrogen (Medium)", "quota": 100},
            {"id": "gemini-4-carbon-high", "name": "Gemini 4 Carbon (High)", "shortName": "Gemini 4 Carbon (High)", "quota": 100},
            {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)", "shortName": "Gemini 4 Neon (High)", "quota": 100},
        ]

    async def check_health(self, detail: bool = False) -> Dict[str, Any]:
        cfg = self._load_config()
        running_tasks = [
            {
                "conversation_id": st.conversation_id,
                "title": st.title or "未命名会话",
                "status": st.raw_status,
                "workspace": st.workspace,
            }
            for st in self._sessions.values()
            if st.is_running
        ]

        agy_cmd: List[str] = []
        version = ""
        ok = False
        err_msg = ""
        try:
            agy_cmd = resolve_agy_command(cfg)
            now = time.monotonic()
            cached_ts, cached_ver = self._version_cache
            if cached_ver and (now - cached_ts) < 60.0:
                version = cached_ver
                ok = True
            else:
                rc, out, err = await self._run_short_cli(["--version"], timeout=6.0)
                if rc == 0:
                    version = out.strip().splitlines()[0] if out.strip() else "unknown"
                    self._version_cache = (now, version)
                    ok = True
                else:
                    err_msg = err.strip() or out.strip()
        except Exception as exc:
            err_msg = str(exc)

        info: Dict[str, Any] = {
            "ok": ok,
            "engine": "agy-cli-headless",
            "agy_version": version,
            "running_task_count": len(running_tasks),
            "running_tasks": running_tasks,
        }
        if detail:
            skip_perms = bool(cfg.get("dangerously_skip_permissions", False))
            info["agy_bin"] = agy_cmd[0] if agy_cmd else ""
            info["agent_mode"] = "always-proceed (turbo)" if skip_perms else cfg.get("agent_mode", "auto")
            info["sandbox"] = False if skip_perms else bool(cfg.get("sandbox", True))
            info["mcp_turbo_mode"] = bool(cfg.get("mcp_turbo_mode", False))
            info["force_effort"] = cfg.get("force_effort", "")
            info["effective_default_model"] = resolve_model_arg("default", cfg)
        if err_msg:
            info["error"] = err_msg
        return info
