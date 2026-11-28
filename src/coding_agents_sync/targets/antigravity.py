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

from ..ir import resolve
from ..limits import antigravity_path
from ..models import SyncContext
from ..output.plan import Diagnostic, NativeValue, OwnedFile, OwnedTree, Plan
from ..sources import (
    AgentTool,
    Decision,
    McpServerSource,
    PermissionSource,
    PermissionTool,
    SourceBundle,
)
from .claude import permission_values as claude_permission_values
from .claude import shell_entries as claude_shell_entries
from .permissions import (
    UNWRAP_HOOK_PATH,
    UNWRAP_TIMEOUT_SECONDS,
    fold_edit_write,
    unwrap_binary,
    unwrap_rules,
)
from .support import (
    collision_error,
    command_tree,
    declared_trees,
    markdown,
    mcp_servers,
    mcp_tool_decisions,
    native_inputs,
    skill_collisions,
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
    sources: SourceBundle,
    permissions: PermissionSource,
    tools: Mapping[PermissionTool, Decision],
    root: Path,
) -> tuple[list[OwnedFile], NativeValue]:
    """shell-unwrap's hook and the rules it reads beside itself: Claude's
    whole permission set, whose decisions it already makes, since no native
    command rule is written."""
    script = root / UNWRAP_HOOK_PATH
    rules = {
        pointer[1]: value
        for pointer, value in claude_permission_values(
            sources, tools, {"allow": [], "ask": [], "deny": []}
        )
        if pointer[0] == "permissions"
    }
    hook = {
        "matcher": "run_command",
        "hooks": [
            {
                "type": "command",
                "command": f"{shlex.quote(script.as_posix())} antigravity",
                "timeout": UNWRAP_TIMEOUT_SECONDS,
            }
        ],
    }
    files = [
        unwrap_binary(script, root),
        unwrap_rules(
            script.with_suffix(".json"),
            root,
            rules,
            permissions,
            claude_shell_entries,
        ),
    ]
    return files, NativeValue(
        "antigravity-hooks",
        root / "hooks.json",
        ("coding-agents", "PreToolUse"),
        [hook],
    )


def _cli_settings(
    permissions: PermissionSource,
    tools: Mapping[PermissionTool, Decision],
    servers: list[tuple[McpServerSource, dict[str, Any]]],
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
    root = ctx.antigravity
    sources = with_skill_scripts(sources, "antigravity", root, ctx.home)
    files: list[OwnedFile] = []
    trees = [
        OwnedTree(root, (), root, manifest_mode="file", declaration=True),
        *declared_trees(
            root, (("rules", "file"), ("skills", "dir"), ("agents", "file"))
        ),
    ]
    diagnostics: list[Diagnostic] = []

    globals_, issues = resolve("antigravity", sources.globals[:1])
    diagnostics.extend(issues)
    for item in globals_:
        content = (item.source.body.rstrip() + "\n").encode()
        files.append(OwnedFile(root / "AGENTS.md", content, root))

    rules, issues = resolve("antigravity", sources.rules)
    diagnostics.extend(issues)
    for item in rules:
        rule = item.source
        meta = {"trigger": "always_on"}
        if description := rule.description.strip():
            meta["description"] = description
        files.append(
            OwnedFile(
                root / "rules" / f"{rule.stem}.md",
                markdown(meta, rule.body),
                root / "rules",
            )
        )

    skills, issues = resolve("antigravity", sources.skills)
    diagnostics.extend(issues)
    for item in skills:
        skill = item.source
        meta: dict[str, object] = {
            "name": skill.name,
            "description": skill.description,
        }
        if skill.disable_model_invocation:
            meta["disable-model-invocation"] = True
        if skill.metadata:
            meta["metadata"] = skill.metadata
        trees.append(skill_tree(skill, root / "skills", meta))

    # A command becomes a skill the user runs as `/name`, as Antigravity's own
    # migration does.
    collisions = skill_collisions(sources, "antigravity")
    commands, issues = resolve("antigravity", sources.commands)
    diagnostics.extend(issues)
    for item in commands:
        command = item.source
        if command.stem in collisions:
            diagnostics.append(collision_error(command))
            continue
        meta = {
            "name": command.stem,
            "description": command.description,
            "disable-model-invocation": True,
        }
        trees.append(command_tree(command, root / "skills", meta))

    agents, issues = resolve("antigravity", sources.agents)
    diagnostics.extend(issues)
    for item in agents:
        agent = item.source
        denied = {tool for entry in agent.deny for tool in AGENT_DENIES[entry]}
        meta = {
            "name": agent.name,
            "description": " ".join(agent.description.split()),
            "tools": [tool for tool in AGENT_TOOLS if tool not in denied],
            "subagent": True,
            "mainAgent": False,
        }
        files.append(
            OwnedFile(
                root / "agents" / agent.path.name,
                markdown(meta, agent.body),
                root / "agents",
            )
        )

    servers, issues = mcp_servers(sources, "antigravity")
    diagnostics.extend(issues)
    mcp_config = root / "mcp_config.json"
    native_values = [
        NativeValue(
            "antigravity-mcp", mcp_config, ("mcpServers", server.id, key), value
        )
        for server, fields in servers
        for key, value in _server(server, fields).items()
    ]
    if permissions := sources.permissions:
        _, issues = resolve("antigravity", [permissions])
        diagnostics.extend(issues)
        tools, note = fold_edit_write(permissions.tools, "Antigravity")
        if note:
            diagnostics.append(Diagnostic("warning", note, permissions.paths[0]))
        hook_files, hook = _unwrap_hook(sources, permissions, tools, root)
        files.extend(hook_files)
        native_values.append(hook)
        native_values += [
            NativeValue("antigravity-cli", ctx.home / CLI_SETTINGS, pointer, value)
            for pointer, value in _cli_settings(
                permissions, tools, servers, ctx.home
            ).items()
        ]
    native = native_inputs(
        config_root=ctx.config_root,
        target="antigravity",
        root=root,
        surfaces=(
            ("antigravity-cli", ctx.home / CLI_SETTINGS, "antigravity-cli-settings"),
            ("antigravity-mcp", mcp_config, "antigravity-mcp"),
            ("antigravity-hooks", root / "hooks.json", "antigravity-hooks"),
            # The App's own settings; the compiler writes nothing there itself.
            ("antigravity-app", root / "config.json", "antigravity-app"),
        ),
    )
    return Plan(
        tuple((*files, *native.raw)),
        tuple((*trees, native.raw_tree)),
        tuple(native_values),
        tuple(native.patches),
        tuple((*diagnostics, *native.diagnostics)),
    )
