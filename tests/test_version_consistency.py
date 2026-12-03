"""The version must be the same everywhere it is written down.

PyPI takes it from pyproject.toml, users see cognicore.__version__, and the
MCP registry reads server.json. 0.10.4 shipped with __version__ still saying
0.10.3, so they are checked together here.
"""
import json
import re
from pathlib import Path

import cognicore

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE).group(1)


def test_package_version_matches_pyproject():
    assert cognicore.__version__ == _pyproject_version()


def test_mcp_registry_version_matches_pyproject():
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == _pyproject_version()


# Copy-paste install commands pin the exact release (directories ask for it, and an
# unpinned uvx silently runs whatever is newest). Bump these with the release.
PINNED_DOCS = [
    "README.md",
    "docs/claude-desktop-extension.md",
    "plugins/claude-desktop-extension/README.md",
    "docs/launch/kit/registry_submissions.md",
]
# Matches both `--from "cognicore-env[mcp]==X"` and JSON `"--from", "cognicore-env[mcp]==X"`.
UVX_FROM = re.compile(r'--from"?,?\s*"?cognicore-env\[\w+\]([^"`\s]*)')


def test_uvx_commands_pin_the_current_version():
    want = "==" + _pyproject_version()
    found = []
    for name in PINNED_DOCS:
        text = (ROOT / name).read_text(encoding="utf-8")
        # A JSON args entry for the package must follow "--from"; without it uvx looks
        # for a `cognicore-env` executable, which the package doesn't have.
        for m in re.finditer(r'"cognicore-env\[\w+\][^"]*",', text):
            assert "--from" in text[max(0, m.start() - 25):m.start()], f"{name}: uvx args need --from"
        for m in UVX_FROM.finditer(text):
            found.append((name, m.group(1)))
    assert found, "no uvx --from commands found; did the docs move?"
    wrong = [(name, pin or "(unpinned)") for name, pin in found if pin != want]
    assert not wrong, f"uvx commands must pin {want}: {wrong}"
