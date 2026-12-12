"""The Antigravity target, `~/.gemini/config`.

The Antigravity App and the Antigravity CLI (`agy`) read one personal
customization root: `AGENTS.md`, `rules/*.md`, `skills/`, `agents/`,
`mcp_config.json`, and `hooks.json`. shell-unwrap's hook there carries the
whole command policy. The file, web, and MCP rules and the agent mode go to
the CLI's own `settings.json`.
"""

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..models import SyncContext
from ..output.plan import Plan
from ..sources import (
    AgentTool,
    Decision,
    McpServerSource,
    PermissionSource,
    PermissionTool,
    SourceBundle,
)
from .claude import unwrap_policy_file
from .permissions import (
    UNWRAP_HOOK_PATH,
    pre_tool_hook,
    unwrap_binary,
)
from .support import (
    Emitter,
    Servers,
    command_tree,
    instructions,
    markdown,
    mcp_tool_decisions,
    skill_fields,
    skill_tree,
    with_skill_scripts,
)

# The tools an agent file can grant. An agent without `tools` gets a small
# read-only set, so each agent names these, less the ones its `deny` removes.
AGENT_TOOLS = (
    "read_file",
    "edit_file",
    "write_file",
    "run_command",
    "manage_task",
    "search_web",
    "invoke_subagent",
)
# `search_web` both searches and reads pages, so denying either removes it.
AGENT_DENIES: dict[AgentTool, tuple[str, ...]] = {
    "shell": ("run_command", "manage_task"),
    "edit": ("edit_file", "write_file"),
    "webfetch": ("search_web",),
    "websearch": ("search_web",),
    "delegate": ("invoke_subagent",),
}
# The tools shell-unwrap's hook decides: the shell, web search, which no
# permission action of Antigravity's own names, and each tool that reads or
# writes the file or directory one argument names. The CLI's file tools are
# the first three; the rest are the App's.
HOOK_TOOLS = (
    "run_command",
    "search_web",
    "read_file",
    "write_file",
    "edit_file",
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
)
CLI_SETTINGS = Path(".gemini") / "antigravity-cli" / "settings.json"


def _server(server: McpServerSource, fields: dict[str, object]) -> dict[str, object]:
    """A denied tool is withheld from the agent."""
    denied = sorted(
        tool for tool, decision in server.tools.items() if decision == "deny"
    )
    return {
        **fields,
        **({} if server.enabled else {"disabled": True}),
        **({"disabledTools": denied} if denied else {}),
    }


def _unwrap_hook(
    em: Emitter,
    sources: SourceBundle,
    permissions: PermissionSource,
    tools: Mapping[PermissionTool, Decision],
) -> None:
    """shell-unwrap's hook and the rules it reads beside itself: the command
    rules, and Claude's permission set for its path and web search rules. It
    decides every command, web search, and file tool's call."""
    script = em.root / UNWRAP_HOOK_PATH
    # An undecided read or edit is allowed here, as it is for the web tools
    # below; the path rules take a decision to allow the workspace.
    decided: dict[PermissionTool, Decision] = {
        "read": "allow",
        "edit": "allow",
        **tools,
    }
    em.files += [
        unwrap_binary(script, em.root),
        unwrap_policy_file(
            script.with_suffix(".json"), em.root, sources, permissions, decided
        ),
    ]
    command = f"{shlex.quote(script.as_posix())} antigravity"
    em.set(
        "antigravity-hooks",
        ("coding-agents", "PreToolUse"),
        [pre_tool_hook("|".join(HOOK_TOOLS), command)],
    )


def _native_path(pattern: str, home: Path) -> str | None:
    """A path pattern as an Antigravity file rule's target, an exact path or a
    directory covering everything below it, or None when it needs a glob:
    Antigravity's own rules match none."""
    path = pattern.removesuffix("/**")
    if path.startswith("~/"):
        path = (home / path.removeprefix("~/")).as_posix()
    if not path.startswith("/") or any(character in path for character in "*?["):
        return None
    return path


def _cli_settings(
    permissions: PermissionSource,
    tools: Mapping[PermissionTool, Decision],
    servers: Servers,
    home: Path,
) -> dict[tuple[str, ...], Any]:
    """The agent mode and the web and MCP rules, and the file denies a native
    rule can hold; deny outranks ask, and ask outranks allow. The hook decides
    each file tool's call by the path rules, globs included, so no file allow
    or ask is written. A deny also lands here where its path is exact or a
    directory, for a tool the hook does not know."""
    rules: dict[Decision, list[str]] = {"allow": [], "ask": [], "deny": []}
    if tools.get("read", "allow") == "deny":
        rules["deny"].append("read_file(*)")
    if tools.get("edit", "allow") == "deny":
        rules["deny"].append("write_file(*)")
    rules[tools.get("webfetch", "allow")].append("read_url(*)")
    # Denying a read also denies writing.
    rules["deny"] += [
        f"read_file({path})"
        for pattern in (*permissions.secret_paths, *permissions.workspace.deny)
        if (path := _native_path(pattern, home))
    ]
    for server, tool, decision in mcp_tool_decisions(servers):
        if decision != "deny":
            rules[decision].append(f"mcp({server}/{tool})")
    return {
        # Auto mode lets a reviewer model approve commands, and accept-edits
        # approves an edit past an ask rule.
        ("agentMode",): "",
        **{
            ("permissions", decision): list(dict.fromkeys(entries))
            for decision, entries in rules.items()
            if entries
        },
    }


def compile_antigravity(ctx: SyncContext, sources: SourceBundle) -> Plan:
    em = Emitter(
        ctx,
        "antigravity",
        "Antigravity",
        ctx.home / ".gemini" / "config",
        {"rules": "file", "skills": "dir", "agents": "file"},
        {
            "antigravity-cli": (ctx.home / CLI_SETTINGS, "antigravity-cli-settings"),
            "antigravity-mcp": ("mcp_config.json", "antigravity-mcp"),
            "antigravity-hooks": ("hooks.json", "antigravity-hooks"),
            # The App's own settings; the compiler writes nothing there itself.
            "antigravity-app": ("config.json", "antigravity-app"),
        },
    )
    root = em.root
    sources = with_skill_scripts(sources, "antigravity", root, ctx.home)
    for item in em.resolve(sources.globals[:1]):
        em.file("AGENTS.md", instructions(item.source))
    for item in em.resolve(sources.rules):
        rule = item.source
        meta: dict[str, Any] = {"trigger": "always_on"}
        if description := rule.description.strip():
            meta["description"] = description
        em.file(f"rules/{rule.stem}.md", markdown(meta, rule.body))
    for item in em.resolve(sources.skills):
        meta = skill_fields(item.source, "disable-model-invocation", "metadata")
        em.trees.append(skill_tree(item.source, root / "skills", meta))
    # A command becomes a skill the user runs as `/name`, as Antigravity's own
    # migration does.
    for item in em.commands_as_skills(sources):
        command = item.source
        meta = {
            "name": command.stem,
            "description": command.description,
            "disable-model-invocation": True,
        }
        em.trees.append(command_tree(command, root / "skills", meta))
    for item in em.resolve(sources.agents):
        agent = item.source
        denied = {tool for entry in agent.deny for tool in AGENT_DENIES[entry]}
        meta = {
            "name": agent.name,
            "description": " ".join(agent.description.split()),
            "tools": [tool for tool in AGENT_TOOLS if tool not in denied],
            "subagent": True,
            "mainAgent": False,
        }
        em.file(f"agents/{agent.path.name}", markdown(meta, agent.body))
    servers = em.mcp_servers(sources)
    for server, fields in servers:
        em.set_each(
            "antigravity-mcp", ("mcpServers", server.id), _server(server, fields)
        )
    if permissions := sources.permissions:
        tools = em.folded_tools(permissions)
        _unwrap_hook(em, sources, permissions, tools)
        for pointer, value in _cli_settings(
            permissions, tools, servers, ctx.home
        ).items():
            em.set("antigravity-cli", pointer, value)
    return em.plan()
