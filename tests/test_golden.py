"""The neutral fixture's whole compiled output, pinned file by file.

Each generated file is compared with its copy under `tests/golden/`. After an
intended output change, run
`uv run pytest tests/test_golden.py --inline-snapshot=fix` and review the
golden diff: it is the compiler's observable behavior.
"""

import re
import shutil
from pathlib import Path

import pytest
from inline_snapshot import external_file, snapshot

from coding_agents_sync import run_sync
from coding_agents_sync.targets import permissions

FIXTURE_ROOT = Path(__file__).parent / "fixtures/config_root"
GOLDEN = Path(__file__).parent / "golden"
HASH = re.compile(r"sha256:[0-9a-f]{64}")
VENDORED = "<vendored shell-unwrap build>\n"


@pytest.fixture(autouse=True)
def placeholder_binary(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install a placeholder for the shell-unwrap binary, whose bytes and so
    manifest hashes depend on the Go that builds it; `test_sync` installs the
    real one."""
    binary = tmp_path_factory.mktemp("unwrap") / permissions.UNWRAP_NAME
    binary.write_text(VENDORED)
    monkeypatch.setattr(permissions, "unwrap_binary_path", lambda: binary)


def compiled_tree(tmp_path: Path) -> dict[str, str]:
    config_root = shutil.copytree(FIXTURE_ROOT, tmp_path / "config")
    home = tmp_path / "home"
    run_sync(config_root=config_root, home=home)
    outputs = {
        f"home/{path.relative_to(home).as_posix()}": path
        for path in home.rglob("*")
        if path.is_file()
    }
    outputs["config/.coding-agents-native.json"] = (
        config_root / ".coding-agents-native.json"
    )
    # The vendored shell-unwrap bundles are copied byte for byte, which
    # `test_sync` checks; the golden tree pins only where they land.
    texts = {
        name: VENDORED
        if name.endswith(
            ("/shell-unwrap", "/shell-unwrap.js", "/shell-unwrap/index.js")
        )
        else path.read_text().replace(str(tmp_path), "<tmp>")
        for name, path in sorted(outputs.items())
    }
    # Hashes of values that hold the temporary path change on every run; the
    # values themselves are pinned in the target files.
    texts["config/.coding-agents-native.json"] = HASH.sub(
        "sha256:<hash>", texts["config/.coding-agents-native.json"]
    )
    return texts


def test_fixture_compiles_to_the_golden_tree(tmp_path: Path) -> None:
    outputs = compiled_tree(tmp_path)

    assert list(outputs) == snapshot(
        [
            "config/.coding-agents-native.json",
            "home/.agents/skills/.coding-agents-managed.json",
            "home/.agents/skills/sample/SKILL.md",
            "home/.agents/skills/sample/asset.txt",
            "home/.claude.json",
            "home/.claude/.coding-agents-managed.json",
            "home/.claude/CLAUDE.md",
            "home/.claude/agents/.coding-agents-managed.json",
            "home/.claude/agents/sample.md",
            "home/.claude/hooks/shell-unwrap",
            "home/.claude/mcp/.coding-agents-managed.json",
            "home/.claude/mcp/fixture-optional.json",
            "home/.claude/rules/.coding-agents-managed.json",
            "home/.claude/rules/always.md",
            "home/.claude/rules/scoped.md",
            "home/.claude/settings.json",
            "home/.claude/shell-unwrap.json",
            "home/.claude/skills/.coding-agents-managed.json",
            "home/.claude/skills/sample/SKILL.md",
            "home/.claude/skills/sample/asset.txt",
            "home/.codex/.coding-agents-managed.json",
            "home/.codex/AGENTS.md",
            "home/.codex/agents/.coding-agents-managed.json",
            "home/.codex/agents/sample.toml",
            "home/.codex/config.toml",
            "home/.codex/hooks/shell-unwrap",
            "home/.codex/hooks/shell-unwrap.json",
            "home/.codex/rules/.coding-agents-managed.json",
            "home/.codex/rules/coding-agents.rules",
            "home/.codex/skills/.coding-agents-managed.json",
            "home/.coding-agents-managed.json",
            "home/.config/opencode/.coding-agents-managed.json",
            "home/.config/opencode/AGENTS.md",
            "home/.config/opencode/agents/.coding-agents-managed.json",
            "home/.config/opencode/agents/sample.md",
            "home/.config/opencode/commands/.coding-agents-managed.json",
            "home/.config/opencode/commands/sample.md",
            "home/.config/opencode/opencode.json",
            "home/.config/opencode/plugins/shell-unwrap.js",
            "home/.config/opencode/rules/.coding-agents-managed.json",
            "home/.config/opencode/rules/always.md",
            "home/.config/opencode/rules/scoped.md",
            "home/.config/opencode/shell-unwrap",
            "home/.config/opencode/shell-unwrap.json",
            "home/.config/opencode/skills/.coding-agents-managed.json",
            "home/.cursor/.coding-agents-managed.json",
            "home/.cursor/agents/.coding-agents-managed.json",
            "home/.cursor/agents/sample.md",
            "home/.cursor/cli-config.json",
            "home/.cursor/hooks.json",
            "home/.cursor/hooks/shell-unwrap",
            "home/.cursor/hooks/shell-unwrap.json",
            "home/.cursor/mcp.json",
            "home/.cursor/permissions.json",
            "home/.cursor/rules/.coding-agents-managed.json",
            "home/.cursor/rules/always.mdc",
            "home/.cursor/rules/coding-agents-global.mdc",
            "home/.cursor/rules/scoped.mdc",
            "home/.cursor/settings.json",
            "home/.cursor/skills/.coding-agents-managed.json",
            "home/.cursorignore",
            "home/.gemini/antigravity-cli/settings.json",
            "home/.gemini/config/.coding-agents-managed.json",
            "home/.gemini/config/AGENTS.md",
            "home/.gemini/config/agents/.coding-agents-managed.json",
            "home/.gemini/config/agents/sample.md",
            "home/.gemini/config/hooks.json",
            "home/.gemini/config/hooks/shell-unwrap",
            "home/.gemini/config/hooks/shell-unwrap.json",
            "home/.gemini/config/mcp_config.json",
            "home/.gemini/config/rules/.coding-agents-managed.json",
            "home/.gemini/config/rules/always.md",
            "home/.gemini/config/rules/scoped.md",
            "home/.gemini/config/skills/.coding-agents-managed.json",
            "home/.gemini/config/skills/sample/SKILL.md",
            "home/.gemini/config/skills/sample/asset.txt",
            "home/.pi/agent/.coding-agents-managed.json",
            "home/.pi/agent/AGENTS.md",
            "home/.pi/agent/agents/.coding-agents-managed.json",
            "home/.pi/agent/agents/sample.md",
            "home/.pi/agent/extensions/pi-permission-system/config.json",
            "home/.pi/agent/extensions/shell-unwrap/index.js",
            "home/.pi/agent/extensions/shell-unwrap/shell-unwrap",
            "home/.pi/agent/extensions/shell-unwrap/shell-unwrap.json",
            "home/.pi/agent/mcp.json",
            "home/.pi/agent/prompts/.coding-agents-managed.json",
            "home/.pi/agent/settings.json",
            "home/.pi/agent/skills/.coding-agents-managed.json",
        ]
    )
    for name, text in outputs.items():
        assert text == external_file(GOLDEN / name, format=".txt"), name
