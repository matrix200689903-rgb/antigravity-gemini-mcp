import asyncio
import json
import subprocess
import sys
from pathlib import Path
import httpx
import pytest


def _build_relay_gateway(tmp_path: Path, fake_agy_script: Path):
    from gateway import create_gateway_app

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "server_state"
    state_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = state_dir / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 18900,
                "auth_token": "relay-secret-token-1234567890",
                "workspace_roots": [str(ws_root)],
                "restrict_to_workspace_roots": True,
                "agy_bin": sys.executable,
                "agy_prefix_args": [str(fake_agy_script)],
                "agent_mode": "auto",
                "sandbox": True,
            }
        ),
        encoding="utf-8",
    )
    app = create_gateway_app(config_path=cfg_path, state_dir=state_dir)
    return app, ws_root, state_dir


async def _mcp_call(client: httpx.AsyncClient, name: str, arguments: dict) -> dict:
    resp = await client.post(
        "/mcp",
        headers={"Authorization": "Bearer relay-secret-token-1234567890"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200
    return resp.json()["result"]


def test_write_and_edit_workspace_file_with_crlf_and_sandbox_guards(tmp_path: Path, fake_agy_script: Path):
    app, ws_root, state_dir = _build_relay_gateway(tmp_path, fake_agy_script)
    proj = ws_root / "app_repo"
    proj.mkdir()

    # Pre-create a CRLF file on Windows to ensure LF old_text matches & preserves CRLF
    crlf_file = proj / "calc.py"
    crlf_file.write_bytes(b"def add(a, b):\r\n    return a - b\r\n")

    # Also create a .git dir to ensure .git internal writes are blocked
    (proj / ".git" / "hooks").mkdir(parents=True)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            # 1. write_workspace_file creates a new test file
            w_ok = await _mcp_call(
                c,
                "write_workspace_file",
                {
                    "path": str(proj / "test_calc.py"),
                    "content": "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                    "mode": "create_only",
                },
            )
            assert w_ok["isError"] is False
            assert (proj / "test_calc.py").exists()

            # create_only refuses to clobber existing file
            w_dup = await _mcp_call(
                c,
                "write_workspace_file",
                {"path": str(proj / "test_calc.py"), "content": "overwrite", "mode": "create_only"},
            )
            assert w_dup["isError"] is True

            # 2. Sandbox blocks writing outside workspace_roots or inside .git/
            w_outside = await _mcp_call(
                c,
                "write_workspace_file",
                {"path": str(state_dir / "pwn.txt"), "content": "bad"},
            )
            assert w_outside["isError"] is True

            w_git_hook = await _mcp_call(
                c,
                "write_workspace_file",
                {"path": str(proj / ".git" / "hooks" / "pre-commit"), "content": "#!/bin/sh\n"},
            )
            assert w_git_hook["isError"] is True

            # 3. edit_workspace_file fixes the bug in calc.py (matching LF against CRLF and keeping CRLF!)
            e_ok = await _mcp_call(
                c,
                "edit_workspace_file",
                {
                    "path": str(crlf_file),
                    "old_text": "def add(a, b):\n    return a - b",
                    "new_text": "def add(a, b):\n    return a + b",
                },
            )
            assert e_ok["isError"] is False
            raw_after = crlf_file.read_bytes()
            assert raw_after == b"def add(a, b):\r\n    return a + b\r\n"

            # Ambiguous non-unique match is rejected when replace_all=False
            dup_file = proj / "dup.txt"
            dup_file.write_text("item = 1\nitem = 1\n", encoding="utf-8")
            e_ambig = await _mcp_call(
                c,
                "edit_workspace_file",
                {"path": str(dup_file), "old_text": "item = 1", "new_text": "item = 2"},
            )
            assert e_ambig["isError"] is True

    asyncio.run(_run())


def test_run_workspace_test_executes_pytest_without_agy_quota_and_blocks_unsafe_args(
    tmp_path: Path, fake_agy_script: Path
):
    app, ws_root, _ = _build_relay_gateway(tmp_path, fake_agy_script)
    proj = ws_root / "math_proj"
    proj.mkdir()
    (proj / "math_mod.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    (proj / "test_math_mod.py").write_text(
        "from math_mod import mul\n\n"
        "def test_mul_ok():\n    assert mul(3, 4) == 12\n",
        encoding="utf-8",
    )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            res = await _mcp_call(
                c,
                "run_workspace_test",
                {
                    "path": str(proj),
                    "runner": "pytest",
                    "target": "test_math_mod.py",
                    "keyword": "test_mul_ok",
                },
            )
            assert res["isError"] is False
            payload = json.loads(res["content"][0]["text"])
            assert payload["ok"] is True
            assert payload["exit_code"] == 0
            assert "1 passed" in payload["output"]

            # Ensure fake_agy was NEVER called (zero agy quota consumed!)
            assert not (tmp_path / "fake_agy_calls.jsonl").exists()

            # Block unknown runner or shell-like keyword injection
            bad_runner = await _mcp_call(
                c,
                "run_workspace_test",
                {"path": str(proj), "runner": "powershell"},
            )
            assert bad_runner["isError"] is True

            bad_kw = await _mcp_call(
                c,
                "run_workspace_test",
                {"path": str(proj), "runner": "pytest", "keyword": "ok; rm -rf /"},
            )
            assert bad_kw["isError"] is True

            bad_target = await _mcp_call(
                c,
                "run_workspace_test",
                {"path": str(proj), "runner": "pytest", "target": "../../outside.py"},
            )
            assert bad_target["isError"] is True

    asyncio.run(_run())


def test_sync_handoff_state_roundtrip_and_auto_injects_into_agy_dispatch(
    tmp_path: Path, fake_agy_script: Path
):
    app, ws_root, _ = _build_relay_gateway(tmp_path, fake_agy_script)
    proj = ws_root / "relay_proj"
    proj.mkdir()
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=proj, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=proj, check=True, capture_output=True)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            # 1. Gemini Task Mode writes HANDOFF.md before dispatching to agy
            upd = await _mcp_call(
                c,
                "sync_handoff_state",
                {
                    "path": str(proj),
                    "action": "update",
                    "goal": "Implement JWT refresh endpoint",
                    "active_owner": "agy",
                    "status": "queued",
                    "completed_items": ["Designed token schema"],
                    "next_steps": ["Implement /auth/refresh", "Add pytest coverage"],
                    "notes": "Keep backward compatibility with /auth/login",
                },
            )
            assert upd["isError"] is False
            handoff_file = proj / "HANDOFF.md"
            assert handoff_file.exists()
            md_text = handoff_file.read_text(encoding="utf-8")
            assert "Implement JWT refresh endpoint" in md_text
            assert "Implement /auth/refresh" in md_text

            # 2. Reading handoff state returns HANDOFF.md + live git status + recent commits
            rd = await _mcp_call(c, "sync_handoff_state", {"path": str(proj), "action": "read"})
            assert rd["isError"] is False
            rdata = json.loads(rd["content"][0]["text"])
            assert rdata["exists"] is True
            assert "Implement JWT refresh endpoint" in rdata["handoff_markdown"]
            assert "initial commit" in rdata["recent_commits"]

            # 3. Dispatching a task to agy in a project with HANDOFF.md automatically attaches handoff hint
            dispatched = await _mcp_call(
                c,
                "create_and_send_task",
                {
                    "prompt": "Pick up next_steps and finish task",
                    "project_path": str(proj),
                    "wait_seconds": 3,
                },
            )
            assert dispatched["isError"] is False
            d_obj = json.loads(dispatched["content"][0]["text"])
            assert "HANDOFF.md" in d_obj["latest_response"]

    asyncio.run(_run())
