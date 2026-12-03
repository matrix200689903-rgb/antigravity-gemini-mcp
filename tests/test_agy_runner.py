import asyncio
import json
import sys
from pathlib import Path
import pytest

from agy_runner import (
    AgySessionManager,
    parse_conversations_list_output,
    parse_models_output,
    resolve_model_arg,
)


def _make_cfg(tmp_path: Path, fake_agy_script: Path) -> dict:
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    return {
        "host": "127.0.0.1",
        "port": 18900,
        "auth_token": "super-secret-random-token-123456",
        "workspace_roots": [str(ws)],
        "agy_bin": sys.executable,
        "agy_prefix_args": [str(fake_agy_script)],
        "agent_mode": "auto",
        "sandbox": True,
        "model_tiers": {
            "default": "",
            "fast": "Gemini 4 Hydrogen (Medium)",
            "strong": "Gemini 4 Carbon (High)",
        },
    }


def test_start_task_streams_ndjson_and_preserves_multiline_metacharacters(tmp_path: Path, fake_agy_script: Path):
    cfg = _make_cfg(tmp_path, fake_agy_script)
    proj = Path(cfg["workspace_roots"][0]) / "demo_app"
    proj.mkdir(parents=True)

    multiline_prompt = "Line 1: check code\n```python\nx = a & b | c > d\n```\n%PATH% \"quoted\""

    async def _run():
        mgr = AgySessionManager(lambda: cfg, scratch_dir=tmp_path / "scratch")
        started = await mgr.start_task(
            prompt=multiline_prompt,
            project_path=str(proj),
            title="Multiline test",
            model="strong",
        )
        cid = started["conversationId"]
        assert cid.startswith("conv-")

        snap = await mgr.wait_for_turn(cid, timeout=5.0)
        assert snap["is_running"] is False
        assert snap["has_error"] is False
        assert snap["recent_tools"] == ["run_command"]
        assert multiline_prompt in snap["latest_response"]
        assert "MODEL=Gemini 4 Carbon (High)" in snap["latest_response"]
        assert snap["usage"]["total_tokens"] == 125

    asyncio.run(_run())


def test_send_followup_passes_conversation_id_and_appends_turn(tmp_path: Path, fake_agy_script: Path):
    cfg = _make_cfg(tmp_path, fake_agy_script)
    proj = Path(cfg["workspace_roots"][0]) / "demo_app"
    proj.mkdir(parents=True)

    async def _run():
        mgr = AgySessionManager(lambda: cfg, scratch_dir=tmp_path / "scratch")
        started = await mgr.start_task(prompt="First turn", project_path=str(proj))
        cid = started["conversationId"]
        first = await mgr.wait_for_turn(cid, timeout=5.0)
        assert first["assistant_msg_count"] == 1

        await mgr.send_followup(cid, content="Second turn follow-up", model="fast")
        second = await mgr.wait_for_turn(cid, timeout=5.0)
        assert second["assistant_msg_count"] == 2
        assert "Second turn follow-up" in second["latest_response"]
        assert "MODEL=Gemini 4 Hydrogen (Medium)" in second["latest_response"]

    asyncio.run(_run())


def test_stop_task_terminates_running_process(tmp_path: Path, fake_agy_script: Path):
    cfg = _make_cfg(tmp_path, fake_agy_script)

    async def _run():
        mgr = AgySessionManager(lambda: cfg, scratch_dir=tmp_path / "scratch")
        started = await mgr.start_task(prompt="Run SLOW_TASK please")
        cid = started["conversationId"]

        live = mgr.get_task_snapshot(cid)
        assert live["is_running"] is True

        stopped = await mgr.stop_task(cid)
        assert stopped["ok"] is True
        assert stopped["status"] in ("CANCELED", "INTERRUPTED")

        after = mgr.get_task_snapshot(cid)
        assert after["is_running"] is False

    asyncio.run(_run())


def test_early_cli_error_marks_error_without_hanging(tmp_path: Path, fake_agy_script: Path):
    cfg = _make_cfg(tmp_path, fake_agy_script)

    async def _run():
        mgr = AgySessionManager(lambda: cfg, scratch_dir=tmp_path / "scratch")
        started = await mgr.start_task(prompt="TRIGGER_AUTH_ERROR")
        cid = started["conversationId"]
        snap = await mgr.wait_for_turn(cid, timeout=3.0)
        assert snap["is_running"] is False
        assert snap["has_error"] is True
        assert "authentication required" in snap["latest_response"].lower()

    asyncio.run(_run())


def test_model_tier_mapping_and_flag_injection_guard():
    cfg = {
        "default_model": "MODEL_PLACEHOLDER_M526",
        "model_tiers": {
            "default": "",
            "fast": "Gemini 4 Hydrogen (Medium)",
            "strong": "Gemini 4 Carbon (High)",
        },
    }
    assert resolve_model_arg("", cfg) == ""
    assert resolve_model_arg("default", cfg) == ""
    assert resolve_model_arg("fast", cfg) == "Gemini 4 Hydrogen (Medium)"
    assert resolve_model_arg("strong", cfg) == "Gemini 4 Carbon (High)"
    assert resolve_model_arg("Gemini 4 Neon (High)", cfg) == "Gemini 4 Neon (High)"
    with pytest.raises(ValueError):
        resolve_model_arg("--dangerously-skip-permissions", cfg)


def test_parse_conversations_list_output():
    sample = (
        "Saved conversations: 2 (total 35.8 MB)\n\n"
        "ID                                    SIZE     MODIFIED          STATUS  TITLE\n"
        "0f6f107f-c720-4c9a-8e12-7d4b1f9a2c08  21.6 MB  2026-11-20 14:32  idle    API cleanup\n"
        "9b2a4c11-e081-4f3d-a516-2e8c4b7d1a93  14.2 MB  2026-11-27 09:15  active  Fix cache miss\n"
    )
    parsed = parse_conversations_list_output(sample)
    assert len(parsed) == 2
    assert parsed[0]["id"] == "0f6f107f-c720-4c9a-8e12-7d4b1f9a2c08"
    assert parsed[0]["title"] == "API cleanup"
    assert parsed[0]["status"] == "IDLE"
    assert parsed[1]["id"] == "9b2a4c11-e081-4f3d-a516-2e8c4b7d1a93"
    assert parsed[1]["status"] == "RUNNING"


def test_parse_models_output_handles_real_tab_separated_cli_output():
    raw = (
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
        "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
    )
    models = parse_models_output(raw)
    assert len(models) == 3
    assert models[0]["id"] == "gemini-4-neon-high"
    assert models[0]["name"] == "Gemini 4 Neon (High)"
    assert models[2]["id"] == "gemini-4-hydrogen-medium"


def test_force_effort_xhigh_upgrades_models_safely():
    cfg = {
        "force_effort": "xhigh",
        "model_tiers": {
            "default": "",
            "fast": "gemini-4-hydrogen-medium",
            "strong": "gemini-4-carbon-medium",
            "neon": "gemini-4-neon-high",
        },
    }
    assert resolve_model_arg("", cfg) == "gemini-4-neon-xhigh"
    assert resolve_model_arg("default", cfg) == "gemini-4-neon-xhigh"
    assert resolve_model_arg("neon", cfg) == "gemini-4-neon-xhigh"
    assert resolve_model_arg("gemini-4-neon-low", cfg) == "gemini-4-neon-xhigh"
    assert resolve_model_arg("fast", cfg) == "gemini-4-hydrogen-xhigh"
    # Carbon maxes out at 'high' in agy CLI; ensure it upgrades safely to 'high' instead of invalid '-xhigh'
    assert resolve_model_arg("strong", cfg) == "gemini-4-carbon-high"
    assert resolve_model_arg("gemini-pro-orchestrator-neon", cfg) == "gemini-pro-orchestrator-neon"


