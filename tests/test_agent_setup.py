"""cognicore setup codex: one idempotent, removable block in Codex's AGENTS.md."""
from cognicore.agent_setup import BEGIN, END, setup_codex


def test_setup_codex_adds_once_keeps_user_text_and_removes(tmp_path):
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# My rules\nAlways use tabs.\n", encoding="utf-8")

    assert "Added" in setup_codex(str(tmp_path))
    first = agents.read_text(encoding="utf-8")
    assert first.startswith("# My rules\nAlways use tabs.\n") and first.count(BEGIN) == 1
    assert "cognicore_resume_session" in first and "cognicore_save_session" in first

    assert "already has" in setup_codex(str(tmp_path))
    assert agents.read_text(encoding="utf-8") == first

    assert "Removed" in setup_codex(str(tmp_path), remove=True)
    assert agents.read_text(encoding="utf-8") == "# My rules\nAlways use tabs.\n"
    assert "nothing to remove" in setup_codex(str(tmp_path), remove=True)


def test_setup_codex_creates_file_and_honours_codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    setup_codex()
    text = (tmp_path / "home" / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith(BEGIN) and text.rstrip().endswith(END)


def test_servers_send_actionable_instructions():
    import pytest

    pytest.importorskip("mcp")
    from cognicore.mcp.server import MEMORY_INSTRUCTIONS, create_mcp_server

    assert create_mcp_server().instructions == MEMORY_INSTRUCTIONS
    assert "cognicore_resume_session" in MEMORY_INSTRUCTIONS
    # The hosted server has its own instructions: recall when the work needs it, save only with consent.
    remote = pytest.importorskip("cognicore.connectors.remote")
    assert remote.mcp.instructions == remote.HOSTED_INSTRUCTIONS
    assert "cognicore_recall" in remote.HOSTED_INSTRUCTIONS and "cognicore_resume_session" in remote.HOSTED_INSTRUCTIONS


def _old_style_hooks(home, python="C:/old/python.exe"):
    """hooks.json as setup wrote it before the Windows fix: commandWindows without PowerShell's call operator."""
    import json

    def h(args):
        cmd = f'"{python}" -m cognicore.hooks {args} --agent codex'
        return {"hooks": [{"type": "command", "command": cmd, "commandWindows": cmd}]}
    doc = {"hooks": {"SessionStart": [h("session-start")], "Stop": [h("save")], "PreCompact": [h("save")],
                     "Notification": [{"hooks": [{"type": "command", "command": "notify-send hi"}]}]}}
    (home / "hooks.json").write_text(json.dumps(doc), encoding="utf-8")


def _powershell():
    import shutil
    return shutil.which("pwsh") or shutil.which("powershell")


def test_codex_windows_hook_command_runs_under_powershell(tmp_path):
    """Codex on Windows runs commandWindows with PowerShell. The generated command must run there."""
    import json
    import os
    import subprocess
    import sys

    import pytest

    from cognicore.agent_setup import setup_codex_hooks

    ps = _powershell()
    if not ps:
        pytest.skip("PowerShell is not installed")
    setup_codex_hooks(str(tmp_path), python=sys.executable)
    doc = json.loads((tmp_path / "hooks.json").read_text(encoding="utf-8"))
    handlers = [h for groups in doc["hooks"].values() for g in groups for h in g["hooks"]]
    assert handlers and all(h["commandWindows"] == f"& {h['command']}" for h in handlers)

    env = {**os.environ, "COGNICORE_DATA_DIR": str(tmp_path / "mem"), "HOME": str(tmp_path),
           "USERPROFILE": str(tmp_path), "COGNICORE_AUTO_RESUME": "0"}
    start = doc["hooks"]["SessionStart"][0]["hooks"][0]

    def run(command):
        return subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", command], input="{}",
                              capture_output=True, text=True, env=env, timeout=120)

    fixed = run(start["commandWindows"])
    assert fixed.returncode == 0, fixed.stderr
    assert "ParserError" not in fixed.stderr
    old = run(start["command"])  # the form setup wrote before: PowerShell rejects it, so the hook never ran
    assert old.returncode != 0 and ("Unexpected token" in old.stderr or "ParserError" in old.stderr)


def test_outdated_codex_hooks_are_detected_and_repaired(tmp_path):
    import json

    from cognicore.agent_setup import outdated_codex_hooks, repair_codex_hooks, setup_codex

    _old_style_hooks(tmp_path)
    assert outdated_codex_hooks(str(tmp_path)) == 3
    msg = repair_codex_hooks(str(tmp_path))
    assert "Repaired" in msg and "/hooks" in msg
    assert outdated_codex_hooks(str(tmp_path)) == 0
    assert repair_codex_hooks(str(tmp_path)) == ""  # nothing left to repair
    doc = json.loads((tmp_path / "hooks.json").read_text(encoding="utf-8"))
    ours = [h for groups in doc["hooks"].values() for g in groups for h in g["hooks"] if "cognicore.hooks" in h["command"]]
    assert len(ours) == 3 and all(h["command"].startswith('"C:/old/python.exe"') for h in ours)  # same Python
    assert doc["hooks"]["Notification"][0]["hooks"][0]["command"] == "notify-send hi"  # other hooks kept

    _old_style_hooks(tmp_path)  # re-running setup repairs too, and says so
    assert "Replaced 3" in setup_codex(str(tmp_path))
    assert outdated_codex_hooks(str(tmp_path)) == 0
