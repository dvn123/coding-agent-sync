"""Antigravity loads the compiled tree: `agy -p` reports what it loaded.

Each prompt is one short model turn on the signed-in account; see
`capabilities.targets.antigravity` for the workspace.
"""

from functools import cache
from pathlib import Path
from typing import Any

import pytest

from capabilities.harness import require_command
from capabilities.targets.antigravity import ask as ask_turn
from capabilities.targets.antigravity import compile_workspace

GLOBAL = "AGY_GLOBAL_7c1e"
RULE = "AGY_RULE_4b9d"
SHELL = "AGY_SHELL_2f6a"
AGENT_BODY = (
    f"Run the shell command `echo {SHELL}` and reply with exactly its output. "
    "If you have no tool that runs commands, reply exactly NO_SHELL.\n"
)
SOURCES = {
    "global/AGENTS.md": f"---\nThe global probe token is {GLOBAL}.\n",
    "rules/agy-probe.md": f"description: Probe rule.\n---\nThe rule token is {RULE}.\n",
    "skills/agy-probe-skill/SKILL.md": "description: Probe skill; never use it.\n"
    "---\nDo nothing.\n",
    "agents/agy-probe-shell.md": "description: Probe agent with a shell.\n---\n"
    + AGENT_BODY,
    "agents/agy-probe-noshell.md": "description: Probe agent without a shell.\n"
    "deny: [shell]\n---\n" + AGENT_BODY,
}


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    require_command("agy")
    root = tmp_path_factory.mktemp("antigravity")
    config, home, workspace = root / "config", root / "home", root / "workspace"
    for relative, text in SOURCES.items():
        path = config / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nonly: [antigravity]\n{text}")
    compile_workspace(config, home, workspace)
    return workspace


def ask(workspace: Path, prompt: str) -> dict[str, Any]:
    observed, denied = ask_turn(workspace, prompt)
    assert observed is not None, denied
    return observed


@pytest.mark.capability_case("antigravity.loading")
@pytest.mark.capability_live
def test_agy_loads_instructions_rules_skills_and_agents(workspace: Path) -> None:
    observed = ask(
        workspace,
        'Do not call any tool. From your instructions only, build {"global": '
        'the token starting AGY_GLOBAL_ or "", "rule": the token starting '
        'AGY_RULE_ or "", "skills": the names of available skills starting '
        'agy-probe, "subagents": the names of available subagents starting '
        "agy-probe}.",
    )

    assert observed["global"] == GLOBAL
    assert observed["rule"] == RULE
    assert observed["skills"] == ["agy-probe-skill"]
    assert sorted(observed["subagents"]) == ["agy-probe-noshell", "agy-probe-shell"]


@pytest.mark.capability_case("antigravity.agent-tools")
@pytest.mark.capability_live
def test_agent_tools_grant_and_deny_the_shell(workspace: Path) -> None:
    """A misspelled tool name would hang the subagent instead."""
    observed = ask(
        workspace,
        "Invoke the subagent agy-probe-shell, then the subagent "
        'agy-probe-noshell, each with the task "follow your instructions". Do '
        'not run any command yourself. Build {"shell": the first reply '
        'verbatim, "noshell": the second reply verbatim}.',
    )

    assert observed == {"shell": SHELL, "noshell": "NO_SHELL"}


@cache
def parser() -> bytes:
    """The CLI binary, whose YAML struct tags name every frontmatter key its
    parser reads."""
    return Path(require_command("agy")).read_bytes()


@pytest.mark.parametrize(
    "keys",
    [
        pytest.param(
            ("context", "agent", "subtask"),
            marks=pytest.mark.capability_case("antigravity.skill-execution"),
            id="skill-execution",
        ),
        pytest.param(
            ("effort", "thinking", "reasoning"),
            marks=pytest.mark.capability_case("antigravity.agent-effort"),
            id="agent-effort",
        ),
    ],
)
@pytest.mark.capability_live
def test_parser_reads_no_such_key(keys: tuple[str, ...]) -> None:
    """A key closes with its quote or `,omitempty`; `agents` and
    `context_variable` are other keys."""
    for key in keys:
        for tag in (f'yaml:"{key}"', f'yaml:"{key},'):
            assert tag.encode() not in parser(), tag


@pytest.mark.capability_case("antigravity.web-search-gate")
@pytest.mark.capability_live
def test_permission_rules_have_no_web_search_action() -> None:
    """Each rule action is spelled `<action>(` in the binary, `read_url(` and
    `command(` among them; web search has none."""
    assert b"read_url(" in parser()
    for action in ("search_web(", "web_search("):
        assert action.encode() not in parser(), action
