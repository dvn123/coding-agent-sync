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

from ..limits import antigravity_path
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
    """shell-unwrap's hook and the rules it reads beside itself: Claude's
    whole permission set, whose decisions it already makes, since no native
    command rule is written."""
    script = em.root / UNWRAP_HOOK_PATH
    em.files += [
        unwrap_binary(script, em.root),
        unwrap_policy_file(script.with_suffix(".json"), em.root, sources, tools),
    ]
    command = f"{shlex.quote(script.as_posix())} antigravity"
    em.set(
        "antigravity-hooks",
        ("coding-agents", "PreToolUse"),
        [pre_tool_hook("run_command", command)],
    )


def _cli_settings(
    permissions: PermissionSource,
    tools: Mapping[PermissionTool, Decision],
    servers: Servers,
    home: Path,
) -> dict[tuple[str, ...], Any]:
    """The agent mode and the file, web, and MCP rules; deny outranks ask, and
    ask outranks allow. Default mode reads workspace files unasked and asks
    before every edit, so allowed edits take `write_file(.)`, the workspace."""
    rules: dict[Decision, list[str]] = {"allow": [], "ask": [], "deny": []}
    read, edit = tools.get("read", "allow"), tools.get("edit", "allow")
    if read != "allow":
        rules[read].append("read_file(*)")
    if edit != "ask":
        rules[edit].append("write_file(.)" if edit == "allow" else "write_file(*)")
    rules[tools.get("webfetch", "allow")].append("read_url(*)")
    # Writing a path also grants reading it.
    reach = (
        "write_file" if edit == "allow" else "read_file" if read == "allow" else None
    )
    workspace = permissions.workspace

    def paths(patterns: tuple[str, ...]) -> list[str]:
        return [
            path for pattern in patterns if (path := antigravity_path(pattern, home))
        ]

    if reach:
        if workspace.unmatched == "allow":
            rules["allow"].append(f"{reach}(*)")
        rules["allow"] += [f"{reach}({path})" for path in paths(workspace.allow)]
    rules["ask"] += [
        f"{action}({path})"
        for path in paths(workspace.ask)
        for action in ("read_file", "write_file")
    ]
    rules["ask"] += [f"write_file({path})" for path in paths(workspace.edit_ask)]
    # Denying a read also denies writing.
    rules["deny"] += [
        f"read_file({path})"
        for path in paths((*permissions.secret_paths, *workspace.deny))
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
