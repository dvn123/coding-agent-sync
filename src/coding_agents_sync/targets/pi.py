"""The Pi target, `~/.pi/agent`.

Pi has no permission system or named agents of its own. The compiler installs
`@gotgenes/pi-permission-system` and `@gotgenes/pi-subagents` as pinned Pi
packages and writes the configuration they read, so both versions are the
ones this lowering was checked against.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..ir import applies_to
from ..models import SyncContext
from ..output.patches import PatchError, display_pointer, touches
from ..output.plan import Diagnostic, OwnedFile, OwnedTree, Plan
from ..sources import (
    AgentTool,
    Decision,
    McpServerSource,
    PermissionSource,
    PermissionTool,
    SkillSource,
    SourceBundle,
    StrictModel,
)
from .claude import unwrap_policy_file
from .permissions import (
    UNWRAP_NAME,
    UNWRAP_REASONS,
    UNWRAP_SOURCE,
    denied_paths,
    unwrap_binary,
)
from .support import (
    Emitter,
    Servers,
    instructions,
    markdown,
    mcp_tool_decisions,
    portable_skill,
    shared_skill,
    shared_skills_root,
    with_skill_scripts,
)

PERMISSION_PACKAGE = "npm:@gotgenes/pi-permission-system@46.1.0"
SUBAGENTS_PACKAGE = "npm:@gotgenes/pi-subagents@26.0.2"
PERMISSION_CONFIG = Path("extensions") / "pi-permission-system" / "config.json"
# pi-autoformat's config gets no generated values; a pi-settings patch installs
# the package and a pi-autoformat patch configures it.
AUTOFORMAT_CONFIG = Path("extensions") / "pi-autoformat" / "config.json"

# Each portable tool class and the Pi tools that read or write files for it.
# Unlike Claude and OpenCode, Pi gates `write` apart from `edit`.
PI_TOOL_SURFACES: dict[PermissionTool, tuple[str, ...]] = {
    "read": ("read", "grep", "find", "ls"),
    "edit": ("edit",),
    "write": ("write",),
}
# A child of @gotgenes/pi-subagents receives only the tools its file names, so
# an agent without native `tools` names the built-ins and every MCP tool, which
# is what an agent inherits on the other targets.
PI_AGENT_TOOLS = (
    "read",
    "bash",
    "edit",
    "write",
    "grep",
    "find",
    "ls",
    "codemode",
    "tool_search",
    "mcp__*",
)
# The `permission:` entries each portable agent `deny` lowers to. Pi has no
# built-in web tool and an agent's allowlist above admits no extension tool,
# and the subagents package strips its own tools from every child, so web and
# delegate denials need no entry.
PI_AGENT_DENIES: dict[AgentTool, dict[str, str]] = {
    "shell": {"bash": "deny"},
    "edit": {"edit": "deny", "write": "deny"},
    "webfetch": {},
    "websearch": {},
    "delegate": {},
}


class PiSkillNative(StrictModel):
    name: str | None = None
    description: str | None = None
    license: str | None = None
    metadata: dict[str, Any] | None = None
    compatibility: str | None = None


class PiCommandNative(StrictModel):
    description: str | None = None
    argument_hint: str | None = Field(None, alias="argument-hint")


class PiAgentNative(StrictModel):
    """The @gotgenes/pi-subagents agent file, plus the permission system's
    `permission:` map."""

    description: str | None = None
    display_name: str | None = None
    tools: str | list[str] | None = None
    # `provider/modelId` or a fuzzy name.
    model: str | None = None
    thinking: (
        Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None
    ) = None
    max_turns: int | None = Field(None, ge=0)
    prompt_mode: Literal["append", "replace"] | None = None
    inherit_context: bool | None = None
    run_in_background: bool | None = None
    enabled: bool | None = None
    locked: bool | list[str] | None = None
    permission: dict[str, Any] | None = None


def pi_skill(
    skill: SkillSource, root: Path
) -> tuple[tuple[OwnedTree, ...], list[Diagnostic]]:
    return portable_skill("pi", PiSkillNative, skill, root)


# The permission system matches a command's text, so it misses a wrapped,
# quoted, or looped command. It therefore allows every `bash` call, and
# shell-unwrap's extension, which Pi discovers by its directory, decides each
# one with the binary and the rules beside it: it lets the command run, blocks
# it with the reason, or asks the user. It blocks when the binary cannot run.
UNWRAP_EXTENSION = UNWRAP_SOURCE / "dist/pi/index.js"
UNWRAP_ROOT = Path("extensions/shell-unwrap")


def _unwrap_extension(
    root: Path, sources: SourceBundle, tools: Mapping[PermissionTool, Decision]
) -> list[OwnedFile]:
    directory = root / UNWRAP_ROOT
    return [
        OwnedFile(
            directory / "index.js",
            UNWRAP_EXTENSION.read_bytes(),
            root,
            structured=False,
        ),
        unwrap_binary(directory / UNWRAP_NAME, root),
        unwrap_policy_file(directory / UNWRAP_REASONS, root, sources, tools),
    ]


def _directory_rules(permissions: PermissionSource) -> dict[str, str]:
    """A directory pattern matches only the directory itself, so each root
    also lands with the `/*` that reaches every file below it."""
    workspace = permissions.workspace
    rules = {"*": workspace.unmatched}
    for decision in ("allow", "ask", "deny"):
        for directory in getattr(workspace, decision):
            rules[directory] = decision
            rules[f"{directory}/*"] = decision
    return rules


def _permission_policy(
    permissions: PermissionSource | None, servers: Servers
) -> dict[str, Any]:
    """Each surface of the permission system's `permission` map.

    `*` keeps Pi's own default for every tool no portable field decides. A
    missing `bash` map would inherit it with a startup warning, so it is
    always written; shell-unwrap's extension decides each command.
    """
    policy: dict[str, Any] = {"*": "allow", "bash": {"*": "allow"}}
    if permissions:
        for tool, surfaces in PI_TOOL_SURFACES.items():
            if decision := permissions.tools.get(tool):
                policy.update(dict.fromkeys(surfaces, decision))
        # A per-tool map takes path patterns, where a trailing `*` reaches
        # every file below the directory.
        if edit_ask := permissions.workspace.edit_ask:
            for surface in ("edit", "write"):
                policy[surface] = {
                    "*": policy.get(surface, "allow"),
                    **{f"{directory}/*": "ask" for directory in edit_ask},
                }
        # `path` gates every file tool and every path a command names.
        if denied := denied_paths(permissions):
            policy["path"] = {"*": "allow", **dict.fromkeys(denied, "deny")}
        policy["external_directory"] = _directory_rules(permissions)
    if mcp := {
        f"{server}:{tool}": decision
        for server, tool, decision in mcp_tool_decisions(servers)
    }:
        policy["mcp"] = mcp
    return policy


def _pi_server(server: McpServerSource, fields: dict[str, Any]) -> dict[str, Any]:
    """Pi's `mcpServers` entry, the Claude shape plus the description Pi lists
    the server under, and `enabled: false` for one that starts off."""
    return {
        **fields,
        **({"description": server.description} if server.description else {}),
        **({} if server.enabled else {"enabled": False}),
    }


def compile_pi(ctx: SyncContext, sources: SourceBundle) -> Plan:
    em = Emitter(
        ctx,
        "pi",
        "Pi",
        ctx.home / ".pi" / "agent",
        {"skills": "dir", "prompts": "file", "agents": "file"},
        {
            "pi": ("settings.json", "pi-settings"),
            "pi-mcp": ("mcp.json", "pi-mcp"),
            "pi-permissions": (PERMISSION_CONFIG, "pi-permissions"),
            "pi-autoformat": (AUTOFORMAT_CONFIG, "pi-autoformat"),
        },
    )
    root = em.root
    sources = with_skill_scripts(sources, "pi", root, ctx.home)
    globals_ = em.resolve(sources.globals[:1])
    # Pi reads one context file per directory and has no rules directory, so
    # rules follow the global instructions in it.
    rules_ = em.resolve(sources.rules, raw=False)
    if texts := [item.source for item in (*globals_, *rules_)]:
        em.file("AGENTS.md", instructions(*texts))
    has_shared_skills = False
    for skill in sources.skills:
        if not applies_to(skill, "pi"):
            continue
        if shared_skill(skill):
            has_shared_skills = True
            continue
        tree, issues = pi_skill(skill, root / "skills")
        em.diagnostics += issues
        em.trees += tree
    for item in em.resolve(sources.commands, PiCommandNative):
        command = item.source
        meta = em.meta(
            command.path, {"description": command.description}, item.native, item.raw
        )
        em.file(f"prompts/{command.path.name}", markdown(meta, command.body))
    agents = em.resolve(sources.agents, PiAgentNative)
    for item in agents:
        agent, native = item.source, item.native
        thinking = agent.effort
        if policy := em.model_policy(sources, item, ("model", "thinking")):
            native = native.model_copy(update={"model": policy.model})
            thinking = policy.effort
        if agent.deny:
            denied = {
                surface: decision
                for entry in agent.deny
                for surface, decision in PI_AGENT_DENIES[entry].items()
            }
            native = native.model_copy(
                update={"permission": {**(native.permission or {}), **denied}}
            )
        canonical: dict[str, Any] = {"description": agent.description}
        if native.tools is None:
            canonical["tools"] = list(PI_AGENT_TOOLS)
        if thinking:
            canonical["thinking"] = thinking
        if agent.background:
            canonical["run_in_background"] = True
        meta = em.meta(agent.path, canonical, native, item.raw)
        em.file(f"agents/{agent.path.name}", markdown(meta, agent.body))
    permissions = sources.permissions
    if permissions:
        em.resolve([permissions])
        em.files += _unwrap_extension(root, sources, permissions.tools)
    servers = em.mcp_servers(sources)
    gated = bool(
        permissions
        or any(item.source.deny for item in agents)
        or any(server.tools for server, _ in servers)
    )
    for server, fields in servers:
        em.set_each("pi-mcp", ("mcpServers", server.id), _pi_server(server, fields))
    if packages := [
        *([PERMISSION_PACKAGE] if gated else []),
        *([SUBAGENTS_PACKAGE] if agents else []),
    ]:
        em.set("pi", ("packages",), packages)
    if gated:
        em.set_each(
            "pi-permissions", ("permission",), _permission_policy(permissions, servers)
        )
        # The permission system auto-allows reads below Pi's own directories
        # only, so the shared skills directory joins them.
        if has_shared_skills:
            shared = shared_skills_root(ctx.home).relative_to(ctx.home).as_posix()
            em.set("pi-permissions", ("piInfrastructureReadPaths",), [f"~/{shared}"])
    # Command policy has one writer.
    for operation in em.patches["pi-permissions"].operations:
        if touches(operation.pointer, ("permission", "bash")):
            pointer = display_pointer(operation.pointer)
            raise PatchError(f"pi-permissions patch cannot touch {pointer}")
    return em.plan()
