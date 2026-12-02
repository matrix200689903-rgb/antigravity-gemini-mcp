import json
import sys
import textwrap
from pathlib import Path
import pytest


@pytest.fixture
def fake_agy_script(tmp_path: Path) -> Path:
    """Creates an executable Python script acting as a deterministic fake `agy` CLI."""
    script = tmp_path / "fake_agy.py"
    state_file = tmp_path / "fake_agy_calls.jsonl"
    script.write_text(
        textwrap.dedent(
            f"""\
            import json
            import os
            import signal
            import sys
            import time
            import uuid
            from pathlib import Path

            STATE_FILE = Path({str(state_file)!r})
            args = sys.argv[1:]

            with open(STATE_FILE, "a", encoding="utf-8") as sf:
                sf.write(json.dumps({{"args": args, "cwd": os.getcwd()}}, ensure_ascii=False) + "\\n")

            if "--version" in args:
                print("agy version 1.5.20 (windows/amd64)")
                sys.exit(0)

            if args[:1] == ["models"]:
                print("Available models:")
                print("  Gemini 4 Hydrogen (Medium)")
                print("  Gemini 4 Carbon (High)")
                print("  Gemini 4 Neon (High)")
                sys.exit(0)

            if args[:2] == ["conversations", "list"]:
                print("Saved conversations: 2 (total 35.8 MB)")
                print("")
                print("ID                                    SIZE     MODIFIED          STATUS  TITLE")
                print("0f6f107f-c720-4c9a-8e12-7d4b1f9a2c08  21.6 MB  2026-11-20 14:32  idle    API cleanup")
                print("9b2a4c11-e081-4f3d-a516-2e8c4b7d1a93  14.2 MB  2026-11-27 09:15  active  Fix cache miss")
                sys.exit(0)

            # Headless prompt mode (-p / --print / --prompt)
            prompt = ""
            conv_id = ""
            model = ""
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-p", "--print", "--prompt") and i + 1 < len(args):
                    prompt = args[i + 1]
                    i += 2
                    continue
                if a == "--conversation" and i + 1 < len(args):
                    conv_id = args[i + 1]
                    i += 2
                    continue
                if a == "--model" and i + 1 < len(args):
                    model = args[i + 1]
                    i += 2
                    continue
                i += 1

            if "TRIGGER_AUTH_ERROR" in prompt:
                sys.stderr.write("authentication required: run `agy` interactively to sign in\\n")
                print(json.dumps({{
                    "conversation_id": "",
                    "status": "ERROR",
                    "response": "",
                    "error": "authentication required",
                    "duration_seconds": 0.01,
                    "num_turns": 0,
                    "usage": {{"total_tokens": 0}}
                }}), flush=True)
                sys.exit(1)

            cid = conv_id or f"conv-{{uuid.uuid4().hex[:12]}}"
            init_evt = {{
                "event": "init",
                "conversation_id": cid,
                "init": {{
                    "cwd": os.getcwd(),
                    "tools": ["run_command", "edit_file"],
                    "permission_mode": "auto",
                    "model": model or "Gemini 4 Hydrogen (Medium)",
                }},
            }}
            print(json.dumps(init_evt, ensure_ascii=False), flush=True)

            print(json.dumps({{
                "event": "step_update",
                "step_update": {{
                    "conversation_id": cid,
                    "step_index": 0,
                    "state": "DONE",
                    "step_type": "user_input",
                }},
            }}, ensure_ascii=False), flush=True)

            if "SLOW_TASK" in prompt:
                print(json.dumps({{
                    "event": "step_update",
                    "step_update": {{
                        "conversation_id": cid,
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Working on slow task...",
                    }},
                }}, ensure_ascii=False), flush=True)
                for _ in range(60):
                    time.sleep(0.1)

            print(json.dumps({{
                "event": "step_update",
                "step_update": {{
                    "conversation_id": cid,
                    "step_index": 1,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "pytest -q"}}, "output": "ok"}},
                }},
            }}, ensure_ascii=False), flush=True)

            reply_text = f"ECHO_PROMPT={{prompt}}|MODEL={{model or 'default'}}"
            print(json.dumps({{
                "event": "step_update",
                "step_update": {{
                    "conversation_id": cid,
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": reply_text,
                }},
            }}, ensure_ascii=False), flush=True)

            print(json.dumps({{
                "event": "result",
                "result": {{
                    "conversation_id": cid,
                    "status": "SUCCESS",
                    "response": reply_text,
                    "duration_seconds": 0.12,
                    "num_turns": 1,
                    "usage": {{"input_tokens": 100, "output_tokens": 25, "total_tokens": 125}},
                }},
            }}, ensure_ascii=False), flush=True)
            sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    return script
