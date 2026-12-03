"""
Security & Sandbox primitives for Antigravity Gemini MCP Gateway:
- Constant-time auth token validation with fail-closed guard against empty/placeholder tokens
- Sliding-window failed authentication rate limiter (anti-brute-force)
- Workspace path sandboxing with symlink resolution and hard sensitive-path denylist
"""
from __future__ import annotations

import os
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional

PLACEHOLDER_TOKENS = {
    "",
    "change_me_strong_password",
    "use-a-long-random-string",
    "changeme",
    "password",
}


def is_valid_configured_token(token: Optional[str]) -> bool:
    if not token or not isinstance(token, str):
        return False
    stripped = token.strip()
    if len(stripped) < 8:
        return False
    if stripped.lower() in PLACEHOLDER_TOKENS:
        return False
    return True


def constant_time_equals(provided: Optional[str], expected: Optional[str]) -> bool:
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class AuthRateLimiter:
    """In-memory sliding-window limiter for failed authentication attempts."""

    def __init__(self, max_failures: int = 10, window_sec: float = 600.0) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._failures: Dict[str, Deque[float]] = {}

    def _prune(self, key: str, now: float) -> Deque[float]:
        q = self._failures.get(key)
        if q is None:
            q = deque()
            self._failures[key] = q
        cutoff = now - self.window_sec
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def is_blocked(self, key: str, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        q = self._prune(key, ts)
        return len(q) >= self.max_failures

    def record_failure(self, key: str, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now
        if len(self._failures) > 2048:
            # Evict stale keys to cap memory
            stale = [k for k, v in self._failures.items() if not v or (ts - v[-1]) > self.window_sec]
            for k in stale:
                self._failures.pop(k, None)
        q = self._prune(key, ts)
        q.append(ts)

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


def _is_relative_to(target: Path, base: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def get_sensitive_denied_paths(extra_dirs: Iterable[Path] = ()) -> List[Path]:
    home = Path(os.path.expanduser("~"))
    candidates = [
        home / ".ssh",
        home / ".aws",
        home / ".gnupg",
        home / ".cloudflared",
        home / ".gemini" / "antigravity",
        home / ".gemini" / "antigravity-cli",
        *extra_dirs,
    ]
    resolved: List[Path] = []
    for p in candidates:
        try:
            resolved.append(p.resolve())
        except OSError:
            continue
    return resolved


SENSITIVE_FILENAMES = {
    "config.json",
    "oauth_store.json",
    "cloudflared_state.json",
}
SENSITIVE_SUFFIXES = (".log", ".pid", ".key", ".pem", ".env")


def _is_sensitive_runtime_artifact(resolved: Path) -> bool:
    name_low = resolved.name.lower()
    if name_low in SENSITIVE_FILENAMES or name_low.startswith(".env"):
        return True
    if any(name_low.endswith(suf) or ".log." in name_low for suf in SENSITIVE_SUFFIXES):
        return True
    if any(part.lower() == "scratch" for part in resolved.parts):
        return True
    return False


def resolve_sandboxed_path(
    raw_path: str,
    cfg: Dict[str, Any],
    protected_dirs: Iterable[Path] = (),
    must_exist: bool = True,
    for_write: bool = False,
) -> Path:
    """
    Resolves `raw_path` (including symlinks) and verifies:
    1. Never accesses sensitive user credential directories (`~/.ssh`, `~/.cloudflared`, etc.) or gateway secrets/logs.
    2. Never allows writing inside gateway `protected_dirs` (`server/`), while permitting read-only inspection of non-secret source files if inside `workspace_roots`.
    3. When `restrict_to_workspace_roots` is True (default), requires path inside `workspace_roots`.
    """
    cleaned = (raw_path or "").strip()
    if not cleaned:
        raise ValueError("Path is required")

    try:
        resolved = Path(cleaned).resolve()
    except OSError as exc:
        raise ValueError(f"Invalid path: {cleaned}") from exc

    # Always block user OS credential directories
    for denied in get_sensitive_denied_paths(()):
        if resolved == denied or _is_relative_to(resolved, denied):
            raise PermissionError(f"Access denied to protected credential path: {cleaned}")

    # Always block secret/state/log files anywhere, and block ALL writes inside gateway protected_dirs
    if _is_sensitive_runtime_artifact(resolved):
        raise PermissionError(f"Access denied to sensitive configuration/state file: {cleaned}")

    for pdir in protected_dirs:
        try:
            pres = pdir.resolve()
        except OSError:
            continue
        if resolved == pres or _is_relative_to(resolved, pres):
            if for_write:
                raise PermissionError(f"Write access denied inside live gateway directory: {cleaned}")

    restrict = bool(cfg.get("restrict_to_workspace_roots", True))
    if restrict:
        raw_roots = cfg.get("workspace_roots") or []
        allowed_roots: List[Path] = []
        for r in raw_roots:
            if r:
                try:
                    allowed_roots.append(Path(r).resolve())
                except OSError:
                    continue
        if not allowed_roots:
            raise PermissionError("No workspace_roots configured; filesystem access is blocked")
        if not any(resolved == root or _is_relative_to(resolved, root) for root in allowed_roots):
            raise PermissionError(
                f"Path '{cleaned}' is outside configured workspace_roots"
            )

    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"Path not found: {cleaned}")

    return resolved
