"""
Gemini ↔ Antigravity (`agy`) Direct Relay Toolkit (`server/relay_tools.py`).

Enables two seamless mobile/web Gemini Task Mode workflows without `gemini-cli`:
1. Forward dispatch: Gemini Task Mode writes structured specs / `HANDOFF.md` into the shared local project
   folder, then dispatches `agy` via `create_and_send_task`.
2. Direct quota-exhaustion takeover: When `agy` runs out of quota mid-task, Gemini Task Mode reads `HANDOFF.md`
   + `git_status_diff`, directly edits workspace files (`write_workspace_file`, `edit_workspace_file`), and runs
   allowlisted test suites (`run_workspace_test`) — consuming zero `agy` quota.
"""
from __future__ import annotations

import asyncio
import difflib
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from security import resolve_sandboxed_path

MAX_WRITE_BYTES = 1024 * 1024  # 1 MiB cap per direct MCP file write
SAFE_KEYWORD_RE = re.compile(r"^[A-Za-z0-9_.\-\[\] ]{1,120}$")

DEFAULT_ALLOWED_RUNNERS = {"pytest", "unittest", "ruff", "mypy", "go_test", "cargo_test", "npm_test"}

RELAY_MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "write_workspace_file",
        "description": (
            "Create, overwrite, or append a UTF-8 text file directly inside workspace_roots without invoking `agy` "
            "(consumes zero `agy` quota). Ideal when Gemini Task Mode takes over coding or writes specs/tests."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path inside workspace_roots."},
                "content": {"type": "string", "description": "UTF-8 text content to write."},
                "mode": {
                    "type": "string",
                    "description": "'overwrite' (default), 'create_only' (fails if file exists), or 'append'.",
                },
            },
            "required": ["path", "content"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "edit_workspace_file",
        "description": (
            "Apply a precise search-and-replace edit to an existing source file inside workspace_roots without invoking "
            "`agy` (consumes zero `agy` quota). Automatically preserves CRLF/LF line endings on Windows and returns a unified diff preview."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Existing file path inside workspace_roots."},
                "old_text": {"type": "string", "description": "Exact existing text block to replace (include surrounding lines so it is unique)."},
                "new_text": {"type": "string", "description": "Replacement text block."},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences if true; otherwise requires a unique single match (default false)."},
            },
            "required": ["path", "old_text", "new_text"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "run_workspace_test",
        "description": (
            "Run an allowlisted verification/test runner ('pytest', 'unittest', 'ruff', 'mypy', 'go_test', 'cargo_test', 'npm_test') "
            "directly inside a workspace project without invoking `agy` (zero `agy` quota used, capped at 25s)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Project root directory inside workspace_roots."},
                "runner": {
                    "type": "string",
                    "description": "Allowlisted runner name: 'pytest' (default), 'unittest', 'ruff', 'mypy', 'go_test', 'cargo_test', or 'npm_test'.",
                },
                "target": {"type": "string", "description": "Optional relative file or directory inside the project (e.g. 'tests/test_api.py')."},
                "keyword": {"type": "string", "description": "Optional safe test filter keyword (e.g. '-k' expression for pytest)."},
                "timeout_seconds": {"type": "integer", "description": "Max execution time in seconds (1-25, default 20)."},
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
    {
        "name": "sync_handoff_state",
        "description": (
            "Read or update the shared `HANDOFF.md` relay sheet in a project folder (plus live `git status` and recent commits) "
            "so Gemini Task Mode and `agy` can seamlessly hand off tasks or take over when `agy` quota runs low."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Project directory inside workspace_roots."},
                "action": {"type": "string", "description": "'read' (default) or 'update'."},
                "goal": {"type": "string", "description": "Overall task objective (for action='update')."},
                "active_owner": {"type": "string", "description": "'agy' or 'gemini-task' (for action='update')."},
                "status": {
                    "type": "string",
                    "description": "'queued', 'in_progress', 'agy_quota_paused', 'blocked', or 'completed' (for action='update').",
                },
                "completed_items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Completed milestones so far (for action='update').",
                },
                "next_steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered remaining steps for whoever picks up next (for action='update').",
                },
                "notes": {"type": "string", "description": "Key context, constraints, or failing test details (for action='update')."},
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    },
]


def _creation_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _ensure_not_git_internal(resolved: Path) -> None:
    if any(part.lower() == ".git" for part in resolved.parts):
        raise PermissionError("Direct modification inside .git directory is forbidden")


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
        tmp.replace(target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_workspace_file_sync(
    raw_path: str,
    content: str,
    mode: str,
    cfg: Dict[str, Any],
    protected_dirs: Iterable[Path],
) -> Dict[str, Any]:
    clean_mode = (mode or "overwrite").strip().lower()
    if clean_mode not in ("overwrite", "create_only", "append"):
        raise ValueError(f"Unsupported write mode '{mode}'; expected overwrite, create_only, or append")

    encoded = (content or "").encode("utf-8")
    if len(encoded) > MAX_WRITE_BYTES:
        raise ValueError(f"Content exceeds {MAX_WRITE_BYTES} bytes limit")

    protected_list = list(protected_dirs)
    resolved = resolve_sandboxed_path(raw_path, cfg, protected_dirs=protected_list, must_exist=False, for_write=True)
    _ensure_not_git_internal(resolved)

    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"Target path is a directory: {raw_path}")

    if clean_mode == "create_only" and resolved.exists():
        raise FileExistsError(f"File already exists (mode=create_only): {raw_path}")

    # Re-verify resolved parent directory inside sandbox before creating subdirectories
    resolve_sandboxed_path(str(resolved.parent), cfg, protected_dirs=protected_list, must_exist=False, for_write=True)

    if clean_mode == "append":
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with open(resolved, "ab") as f:
            f.write(encoded)
    else:
        _atomic_write_bytes(resolved, encoded)

    line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    return {
        "ok": True,
        "path": str(resolved),
        "mode": clean_mode,
        "bytes_written": len(encoded),
        "lines": line_count,
    }


def edit_workspace_file_sync(
    raw_path: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
    cfg: Dict[str, Any],
    protected_dirs: Iterable[Path],
) -> Dict[str, Any]:
    if not old_text:
        raise ValueError("old_text must be non-empty")

    protected_list = list(protected_dirs)
    resolved = resolve_sandboxed_path(raw_path, cfg, protected_dirs=protected_list, must_exist=True, for_write=True)
    _ensure_not_git_internal(resolved)
    if not resolved.is_file():
        raise ValueError(f"Target is not a regular file: {raw_path}")

    raw_bytes = resolved.read_bytes()
    if len(raw_bytes) > MAX_WRITE_BYTES * 2:
        raise ValueError("File is too large for inline MCP editing (>2 MiB)")

    try:
        original = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Target file is not valid UTF-8 text") from exc

    uses_crlf = "\r\n" in original
    search_str = old_text
    repl_str = new_text

    count = original.count(search_str)
    if count == 0 and uses_crlf and "\r\n" not in old_text:
        crlf_old = old_text.replace("\n", "\r\n")
        count = original.count(crlf_old)
        if count > 0:
            search_str = crlf_old
            repl_str = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
    elif count > 0 and uses_crlf and "\r\n" not in new_text and "\n" in new_text:
        repl_str = new_text.replace("\n", "\r\n")

    if count == 0:
        raise ValueError("old_text was not found in file; inspect exact lines with read_file_snippet first")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_text matched {count} occurrences; provide more surrounding context lines or set replace_all=true"
        )

    if replace_all:
        updated = original.replace(search_str, repl_str)
        replaced = count
    else:
        updated = original.replace(search_str, repl_str, 1)
        replaced = 1

    _atomic_write_bytes(resolved, updated.encode("utf-8"))

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{resolved.name}",
            tofile=f"b/{resolved.name}",
            lineterm="",
            n=2,
        )
    )
    preview = "\n".join(diff_lines[:80])
    return {
        "ok": True,
        "path": str(resolved),
        "replaced_count": replaced,
        "diff_preview": preview,
    }


def _resolve_project_python(proj_dir: Path) -> str:
    win_venv = proj_dir / ".venv" / "Scripts" / "python.exe"
    if win_venv.exists():
        return str(win_venv)
    posix_venv = proj_dir / ".venv" / "bin" / "python"
    if posix_venv.exists():
        return str(posix_venv)
    return sys.executable


def _build_runner_command(
    proj_dir: Path,
    runner: str,
    rel_target: Optional[str],
    keyword: Optional[str],
) -> List[str]:
    py_exe = _resolve_project_python(proj_dir)

    if runner == "pytest":
        cmd = [py_exe, "-m", "pytest", "-q"]
        if rel_target:
            cmd.append(rel_target)
        if keyword:
            cmd.extend(["-k", keyword])
        return cmd

    if runner == "unittest":
        cmd = [py_exe, "-m", "unittest"]
        if rel_target:
            cmd.append(rel_target)
        return cmd

    if runner == "ruff":
        ruff_bin = shutil.which("ruff") or shutil.which("ruff.exe")
        cmd = [ruff_bin, "check"] if ruff_bin else [py_exe, "-m", "ruff", "check"]
        if rel_target:
            cmd.append(rel_target)
        return cmd

    if runner == "mypy":
        mypy_bin = shutil.which("mypy") or shutil.which("mypy.exe")
        cmd = [mypy_bin] if mypy_bin else [py_exe, "-m", "mypy"]
        cmd.append(rel_target or ".")
        return cmd

    if runner == "go_test":
        go_bin = shutil.which("go") or shutil.which("go.exe")
        if not go_bin:
            raise FileNotFoundError("`go` executable not found in PATH")
        cmd = [go_bin, "test", rel_target or "./..."]
        if keyword:
            cmd.extend(["-run", keyword])
        return cmd

    if runner == "cargo_test":
        cargo_bin = shutil.which("cargo") or shutil.which("cargo.exe")
        if not cargo_bin:
            raise FileNotFoundError("`cargo` executable not found in PATH")
        cmd = [cargo_bin, "test"]
        if keyword:
            cmd.append(keyword)
        return cmd

    if runner == "npm_test":
        npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm_bin:
            raise FileNotFoundError("`npm` executable not found in PATH")
        return [npm_bin, "test"]

    raise ValueError(f"Unsupported test runner: {runner}")


async def run_workspace_test_async(
    raw_path: str,
    runner: str,
    target: Optional[str],
    keyword: Optional[str],
    timeout_seconds: float,
    max_chars: int,
    cfg: Dict[str, Any],
    protected_dirs: Iterable[Path],
) -> Dict[str, Any]:
    protected_list = list(protected_dirs)
    proj_dir = resolve_sandboxed_path(raw_path, cfg, protected_dirs=protected_list, must_exist=True)
    if not proj_dir.is_dir():
        raise ValueError(f"Not a directory: {raw_path}")

    clean_runner = (runner or "pytest").strip().lower()
    allowed = set(cfg.get("allowed_test_runners") or DEFAULT_ALLOWED_RUNNERS)
    if clean_runner not in allowed:
        raise PermissionError(f"Runner '{clean_runner}' is not in allowed_test_runners: {sorted(allowed)}")

    rel_target: Optional[str] = None
    if target and target.strip():
        raw_t = target.strip()
        if raw_t.startswith("-"):
            raise ValueError("target must be a relative path, not a CLI flag")
        resolved_t = resolve_sandboxed_path(str(proj_dir / raw_t), cfg, protected_dirs=protected_list, must_exist=True)
        try:
            rel_target = str(resolved_t.relative_to(proj_dir))
        except ValueError as exc:
            raise PermissionError(f"Test target escapes project directory: {raw_t}") from exc

    clean_kw: Optional[str] = None
    if keyword and keyword.strip():
        clean_kw = keyword.strip()
        if clean_kw.startswith("-") or not SAFE_KEYWORD_RE.match(clean_kw):
            raise ValueError("Invalid keyword filter; only alphanumeric, '_', '.', '-', '[', ']', and spaces allowed")

    cmd = _build_runner_command(proj_dir, clean_runner, rel_target, clean_kw)
    capped_timeout = max(1.0, min(float(timeout_seconds or 20.0), 25.0))
    capped_chars = max(500, min(int(max_chars or 12000), 30000))

    env = os.environ.copy()
    existing_py_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{proj_dir}{os.pathsep}{existing_py_path}" if existing_py_path else str(proj_dir)

    t0 = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(proj_dir),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        creationflags=_creation_flags(),
    )
    timed_out = False
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=capped_timeout)
    except asyncio.TimeoutError:
        timed_out = True
        proc.kill()
        out_b, _ = await proc.communicate()

    elapsed = round(time.monotonic() - t0, 2)
    out_txt = out_b.decode("utf-8", errors="replace")
    rc = -1 if timed_out else int(proc.returncode or 0)
    return {
        "ok": (rc == 0) and (not timed_out),
        "runner": clean_runner,
        "command": cmd,
        "exit_code": rc,
        "timed_out": timed_out,
        "duration_seconds": elapsed,
        "output_truncated": len(out_txt) > capped_chars,
        "output": out_txt[:capped_chars],
    }


async def _collect_git_snapshot(proj_dir: Path) -> tuple[str, str]:
    async def _run_git(git_args: List[str]) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *git_args,
                cwd=str(proj_dir),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=_creation_flags(),
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0:
                return out_b.decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return ""

    status_txt, log_txt = await asyncio.gather(
        _run_git(["status", "--short", "--branch"]),
        _run_git(["log", "-n", "5", "--oneline"]),
    )
    return status_txt, log_txt


def _render_handoff_markdown(
    goal: str,
    active_owner: str,
    status: str,
    completed_items: List[str],
    next_steps: List[str],
    notes: str,
    git_status: str,
) -> str:
    now_utc = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    done_lines = "\n".join(f"- [x] {item.strip()}" for item in completed_items if str(item).strip()) or "- *(none yet)*"
    next_lines = (
        "\n".join(f"{idx}. [ ] {step.strip()}" for idx, step in enumerate(next_steps, 1) if str(step).strip())
        or "1. [ ] *(no pending steps listed)*"
    )
    git_block = git_status or "(not a git repository or clean)"
    notes_block = (notes or "").strip() or "*(none)*"

    return (
        "# HANDOFF — Gemini ↔ Antigravity Relay Sheet\n\n"
        f"- **Updated**: `{now_utc}`\n"
        f"- **Active Owner**: `{active_owner}`\n"
        f"- **Status**: `{status}`\n\n"
        "## Goal\n\n"
        f"{goal.strip() or '*(unspecified)*'}\n\n"
        "## Completed\n\n"
        f"{done_lines}\n\n"
        "## Next Steps\n\n"
        f"{next_lines}\n\n"
        "## Notes & Context\n\n"
        f"{notes_block}\n\n"
        "## Git Snapshot at Handoff\n\n"
        f"```text\n{git_block}\n```\n"
    )


async def sync_handoff_state_async(
    raw_path: str,
    args: Dict[str, Any],
    cfg: Dict[str, Any],
    protected_dirs: Iterable[Path],
) -> Dict[str, Any]:
    protected_list = list(protected_dirs)
    proj_dir = resolve_sandboxed_path(raw_path, cfg, protected_dirs=protected_list, must_exist=True)
    if not proj_dir.is_dir():
        raise ValueError(f"Not a directory: {raw_path}")

    handoff_file = proj_dir / "HANDOFF.md"
    action = str(args.get("action") or "read").strip().lower()
    if action not in ("read", "update"):
        raise ValueError("action must be 'read' or 'update'")

    git_status, recent_commits = await _collect_git_snapshot(proj_dir)

    if action == "update":
        md = _render_handoff_markdown(
            goal=str(args.get("goal") or ""),
            active_owner=str(args.get("active_owner") or "agy"),
            status=str(args.get("status") or "in_progress"),
            completed_items=list(args.get("completed_items") or []),
            next_steps=list(args.get("next_steps") or []),
            notes=str(args.get("notes") or ""),
            git_status=git_status,
        )
        await asyncio.to_thread(
            write_workspace_file_sync,
            str(handoff_file),
            md,
            "overwrite",
            cfg,
            protected_list,
        )

    exists = handoff_file.exists() and handoff_file.is_file()
    current_md = ""
    if exists:
        current_md = await asyncio.to_thread(handoff_file.read_text, encoding="utf-8", errors="replace")

    return {
        "ok": True,
        "action": action,
        "path": str(handoff_file),
        "exists": exists,
        "handoff_markdown": current_md,
        "git_status": git_status,
        "recent_commits": recent_commits,
    }
