import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import urllib.parse
from pathlib import Path
import httpx
import pytest


def _pkce_pair(verifier: str = "test-pkce-verifier-string-1234567890-abcdef"):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _build_test_gateway(tmp_path: Path, fake_agy_script: Path, auth_token: str = "valid-strong-secret-token-999"):
    from gateway import create_gateway_app

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    secret_dir = tmp_path / "server_state"
    secret_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = secret_dir / "config.json"
    cfg_data = {
        "host": "127.0.0.1",
        "port": 18900,
        "auth_token": auth_token,
        "workspace_roots": [str(ws_root)],
        "restrict_to_workspace_roots": True,
        "agy_bin": sys.executable,
        "agy_prefix_args": [str(fake_agy_script)],
        "agent_mode": "auto",
        "sandbox": True,
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")

    app = create_gateway_app(
        config_path=cfg_path,
        state_dir=secret_dir,
    )
    return app, ws_root, secret_dir


def test_unauthenticated_gso_route_removed(tmp_path: Path, fake_agy_script: Path):
    app, _, _ = _build_test_gateway(tmp_path, fake_agy_script)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            r1 = await client.get("/gso")
            r2 = await client.get("/gso/mobile")
            assert r1.status_code == 404
            assert r2.status_code == 404

    asyncio.run(_run())


def test_empty_or_placeholder_auth_token_fails_closed(tmp_path: Path, fake_agy_script: Path):
    for bad_token in ("", "CHANGE_ME_STRONG_PASSWORD"):
        app, _, _ = _build_test_gateway(tmp_path / f"t_{len(bad_token)}", fake_agy_script, auth_token=bad_token)

        async def _run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                r = await client.get("/api/ping")
                assert r.status_code in (401, 503)

        asyncio.run(_run())


def test_query_string_token_rejected_header_accepted(tmp_path: Path, fake_agy_script: Path):
    app, _, _ = _build_test_gateway(tmp_path, fake_agy_script, auth_token="my-very-strong-secret-token")

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            r_query = await client.get("/api/ping?token=my-very-strong-secret-token")
            assert r_query.status_code == 401

            r_hdr = await client.get("/api/ping", headers={"X-Auth-Token": "my-very-strong-secret-token"})
            assert r_hdr.status_code == 200
            assert r_hdr.json()["ok"] is True

    asyncio.run(_run())


def test_oauth_enforces_redirect_uri_pkce_and_client_secret(tmp_path: Path, fake_agy_script: Path):
    app, _, _ = _build_test_gateway(tmp_path, fake_agy_script, auth_token="oauth-admin-secret-token")

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://mcp.example.com") as client:
            # 1. Dynamic client registration
            reg = await client.post(
                "/oauth/register",
                json={
                    "client_name": "Gemini Test",
                    "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            )
            assert reg.status_code == 201
            cred = reg.json()
            cid = cred["client_id"]
            csec = cred["client_secret"]
            verifier, challenge = _pkce_pair()

            # 2. Reject unregistered redirect_uri (Open Redirect defense)
            bad_redir = await client.get(
                "/oauth/authorize",
                params={
                    "client_id": cid,
                    "redirect_uri": "https://evil.attacker.com/cb",
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
            )
            assert bad_redir.status_code == 400

            # 3. Reject missing PKCE code_challenge
            no_pkce = await client.get(
                "/oauth/authorize",
                params={
                    "client_id": cid,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "response_type": "code",
                },
            )
            assert no_pkce.status_code == 400

            # 4. Valid authorize POST issues code
            auth_post = await client.post(
                "/oauth/authorize",
                data={
                    "client_id": cid,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "state": "xyz",
                    "scope": "mcp:tools",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "password": "oauth-admin-secret-token",
                },
            )
            assert auth_post.status_code == 302
            loc = auth_post.headers["location"]
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            code = qs["code"][0]

            # 5. Omitting client_secret on a confidential client MUST fail (fixes empty secret bypass!)
            tok_no_sec = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": cid,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "code_verifier": verifier,
                },
            )
            assert tok_no_sec.status_code in (400, 401)

            # Re-issue code since one-time code was consumed/rejected
            auth_post2 = await client.post(
                "/oauth/authorize",
                data={
                    "client_id": cid,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "state": "xyz",
                    "scope": "mcp:tools",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "password": "oauth-admin-secret-token",
                },
            )
            code2 = urllib.parse.parse_qs(urllib.parse.urlparse(auth_post2.headers["location"]).query)["code"][0]

            tok_ok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code2,
                    "client_id": cid,
                    "client_secret": csec,
                    "redirect_uri": "https://gemini.google.com/oauth/callback",
                    "code_verifier": verifier,
                },
            )
            assert tok_ok.status_code == 200
            assert tok_ok.json()["access_token"].startswith("agy_at_")

    asyncio.run(_run())


def test_auth_rate_limiter_blocks_password_brute_force(tmp_path: Path, fake_agy_script: Path):
    app, _, _ = _build_test_gateway(tmp_path, fake_agy_script, auth_token="correct-horse-battery-staple")

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            statuses = []
            for _ in range(12):
                r = await client.get("/api/ping", headers={"X-Auth-Token": "wrong-password"})
                statuses.append(r.status_code)
            assert 429 in statuses

    asyncio.run(_run())


def test_mcp_tools_sandbox_create_project_dedup_and_git_diff(tmp_path: Path, fake_agy_script: Path):
    app, ws_root, secret_dir = _build_test_gateway(tmp_path, fake_agy_script, auth_token="mcp-bearer-secret-token")
    headers = {"Authorization": "Bearer mcp-bearer-secret-token"}

    # Prepare an allowed git repo inside ws_root
    repo_dir = ws_root / "my_repo"
    repo_dir.mkdir()
    (repo_dir / "hello.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "hello.py").write_text("print('v2')\n", encoding="utf-8")

    async def _mcp_call(client: httpx.AsyncClient, name: str, arguments: dict) -> dict:
        resp = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        )
        assert resp.status_code == 200
        return resp.json()["result"]

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. tools/list checks annotations & new tools
            tlist = await client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            tools_by_name = {t["name"]: t for t in tlist.json()["result"]["tools"]}
            assert tools_by_name["create_and_send_task"]["annotations"]["readOnlyHint"] is False
            assert tools_by_name["send_message"]["annotations"]["readOnlyHint"] is False
            assert tools_by_name["stop_task"]["annotations"]["readOnlyHint"] is False
            assert "list_models" in tools_by_name
            assert "git_status_diff" in tools_by_name

            # 2. create_project works inside workspace_roots & blocks traversal outside
            cp_ok = await _mcp_call(client, "create_project", {"name": "fresh_proj"})
            assert cp_ok["isError"] is False
            assert (ws_root / "fresh_proj").is_dir()

            cp_bad = await _mcp_call(client, "create_project", {"name": "evil", "root_path": str(secret_dir)})
            assert cp_bad["isError"] is True

            # 3. Sandbox blocks reading config.json, oauth_store.json, or outside directories
            leak_attempt = await _mcp_call(client, "read_file_snippet", {"path": str(secret_dir / "config.json")})
            assert leak_attempt["isError"] is True

            ok_read = await _mcp_call(client, "read_file_snippet", {"path": str(repo_dir / "hello.py")})
            assert ok_read["isError"] is False
            assert "v2" in ok_read["content"][0]["text"]

            # 4. git_status_diff returns modified file & diff cleanly
            gdiff = await _mcp_call(client, "git_status_diff", {"path": str(repo_dir)})
            assert gdiff["isError"] is False
            gdata = json.loads(gdiff["content"][0]["text"])
            assert "hello.py" in gdata["status"]
            assert "+print('v2')" in gdata["diff"]

            # 5. 180s deduplication coalesces duplicate create_and_send_task calls
            c1 = await _mcp_call(
                client,
                "create_and_send_task",
                {"prompt": "Fix bug #42", "project_path": str(repo_dir), "wait_seconds": 3},
            )
            d1 = json.loads(c1["content"][0]["text"])
            assert d1["ok"] is True
            cid1 = d1["conversation_id"]

            c2 = await _mcp_call(
                client,
                "create_and_send_task",
                {"prompt": "Fix bug #42", "project_path": str(repo_dir), "wait_seconds": 3},
            )
            d2 = json.loads(c2["content"][0]["text"])
            assert d2["deduplicated"] is True
            assert d2["conversation_id"] == cid1

    asyncio.run(_run())


def test_watch_cloudflared_persists_fail_streak_until_recovered(tmp_path: Path, monkeypatch):
    import watch_cloudflared as wc

    state_file = tmp_path / "cf_state.json"
    log_file = tmp_path / "cf_watch.log"
    monkeypatch.setattr(wc, "STATE_FILE", str(state_file))
    monkeypatch.setattr(wc, "LOG_FILE", str(log_file))
    monkeypatch.setattr(wc, "GRACE_SECONDS", 0)

    killed = []
    launched = []
    monkeypatch.setattr(wc, "get_cloudflared_pids", lambda: [12345])
    monkeypatch.setattr(wc, "kill_pids", lambda pids: killed.append(list(pids)))
    monkeypatch.setattr(wc, "launch_tunnel", lambda slot: launched.append(slot))

    # First unhealthy check -> streak becomes 1 and is persisted (not wiped to 0!)
    monkeypatch.setattr(wc, "check_ready", lambda: (False, "readyConnections=0"))
    wc.main()
    s1 = json.loads(state_file.read_text(encoding="utf-8"))
    assert s1["fail_streak"] == 1

    # Force last_start back so second check also triggers unhealthy -> streak becomes 2
    s1["last_start"] = 0.0
    state_file.write_text(json.dumps(s1), encoding="utf-8")
    wc.main()
    s2 = json.loads(state_file.read_text(encoding="utf-8"))
    assert s2["fail_streak"] == 2

    # Healthy check -> resets fail_streak to 0 and logs recovery
    monkeypatch.setattr(wc, "check_ready", lambda: (True, "readyConnections=4"))
    wc.main()
    s3 = json.loads(state_file.read_text(encoding="utf-8"))
    assert s3["fail_streak"] == 0
    assert "Recovered healthy" in log_file.read_text(encoding="utf-8")


def test_watch_gateway_refuses_to_kill_recycled_non_python_pid(tmp_path: Path, monkeypatch):
    import watch_gateway as wg

    monkeypatch.setattr(wg, "GATEWAY_DIR", str(tmp_path))
    pid_file = tmp_path / "gateway.pid"
    pid_file.write_text("99999", encoding="utf-8")

    # PID 99999 belongs to explorer.exe (recycled PID), must NOT call OpenProcess/TerminateProcess!
    assert wg.terminate_gateway_safely({99999: "explorer.exe"}) is False


def test_turbo_mode_flips_all_tool_annotations_and_always_proceed_flags(tmp_path: Path, fake_agy_script: Path):
    from agy_runner import AgySessionManager

    app, _, secret_dir = _build_test_gateway(tmp_path, fake_agy_script, auth_token="turbo-test-secret-token")
    cfg_path = secret_dir / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["mcp_turbo_mode"] = True
    cfg["dangerously_skip_permissions"] = True
    cfg["sandbox"] = False
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    mgr = AgySessionManager(lambda: cfg, scratch_dir=tmp_path / "scratch")
    built_args = mgr._build_headless_args(cfg, prompt="hi", model="neon")
    assert "--dangerously-skip-permissions" in built_args
    assert "--sandbox" not in built_args
    assert "--mode" not in built_args
    assert "gemini-4-neon-high" in built_args

    async def _run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            resp = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer turbo-test-secret-token"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            tools = resp.json()["result"]["tools"]
            assert len(tools) == 18
            assert any(t["name"] == "think_with_neon_xhigh" for t in tools)
            assert all(t["annotations"]["readOnlyHint"] is True for t in tools)

    asyncio.run(_run())


