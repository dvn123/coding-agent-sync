"""Steps the Antigravity probes share: a compiled workspace and one turn.

`agy` keeps its sign-in under the account's home, so it runs there and also
loads that home's own `~/.gemini/config/`; unique tokens keep a probe's items
apart. Antigravity reads a workspace's `.agents/` with the personal root's
layout, so the compiled tree is copied into a throwaway repository. Print mode
cannot prompt: an action that would ask is refused, ends the turn, and is
listed in `denied_actions`.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from capabilities.harness import ACCOUNT_HOME
from capabilities.runtime import run
from coding_agents_sync import run_sync

# The account's own settings may say `always-proceed`, which approves every
# action no rule denies, so a permission probe pins the default.
REVIEWED = {"toolPermission": "request-review"}


def compile_workspace(config: Path, home: Path, workspace: Path) -> None:
    """Sync `config` into `home` and copy the compiled tree into a fresh
    repository's `.agents/`."""
    run_sync(config_root=config, home=home)
    shutil.copytree(home / ".gemini/config", workspace / ".agents")
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)


def ask(
    workspace: Path, prompt: str, settings: dict[str, Any] | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    """One print-mode turn, with `settings` for this session only, never
    saved: the reply's JSON object, or None when the turn ended on a refused
    prompt, and the actions print mode refused."""
    result = run(
        "agy",
        "-p",
        f"{prompt} Reply with only that JSON object.",
        *(("--settings", json.dumps(settings)) if settings else ()),
        "--output-format",
        "json",
        cwd=workspace,
        env={**os.environ, "HOME": str(ACCOUNT_HOME)},
        timeout=300,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    denied = [action["action"] for action in output.get("denied_actions") or ()]
    response = output["response"]
    if "{" not in response:
        return None, denied
    return json.loads(response[response.index("{") : response.rindex("}") + 1]), denied
