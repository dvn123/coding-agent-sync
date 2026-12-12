import fnmatch
import re
from pathlib import Path
from typing import Any, Literal

from ..ir import applies_to
from ..models import SyncContext
from ..output.patches import PatchError, display_pointer, touches
from ..output.plan import Diagnostic, NativePatch, NativeValue, OwnedTree, Plan
from ..sources import (
    AgentTool,
    McpServerSource,
    SkillSource,
    SourceBundle,
    StrictModel,
)
from .claude import unwrap_policy_file
from .permissions import (
    UNWRAP_NAME,
    UNWRAP_RULES,
    UNWRAP_SOURCE,
    unwrap_binary,
)
from .support import (
    Emitter,
    instructions,
    markdown,
    mcp_tool_decisions,
    portable_skill,
    shared_skill,
    with_skill_scripts,
)


class OpenCodeSkillNative(StrictModel):
    name: str | None = None
    description: str | None = None
    license: str | None = None
    metadata: dict[str, Any] | None = None
    compatibility: str | None = None


class OpenCodeCommandNative(StrictModel):
    name: str | None = None
    description: str | None = None
    agent: str | None = None
    subagent: bool | None = None
    model: str | None = None


# Agent frontmatter holds only the native ConfigAgent.Info fields
# (packages/schema/src/config/agent.ts); any other key sends the whole file
# through OpenCode's v1 migration. `mode` is a closed set, and `color` is hex
# only: the migration turns anything else into #aaaaaa.
OPENCODE_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
# Claude's agent color names, so one portable color serves both targets.
PORTABLE_COLORS = {
    "red": "#ef4444",
    "orange": "#f97316",
    "yellow": "#eab308",
    "green": "#22c55e",
    "cyan": "#06b6d4",
    "blue": "#3b82f6",
    "purple": "#a855f7",
    "pink": "#ec4899",
}


def _opencode_color(value: object) -> bool:
    return isinstance(value, str) and bool(OPENCODE_HEX_COLOR.fullmatch(value))


class OpenCodeRule(StrictModel):
    action: str
    resource: str = "*"
    effect: Literal["allow", "ask", "deny"]


# The OpenCode permission action each portable agent `deny` entry denies.
OPENCODE_AGENT_TOOLS: dict[AgentTool, str] = {
    "shell": "shell",
    "edit": "edit",
    "webfetch": "webfetch",
    "websearch": "websearch",
    "delegate": "subagent",
}


class OpenCodeAgentNative(StrictModel):
    description: str | None = None
    # `provider/model`, optionally `#variant`.
    model: str | None = None
    # Provider request extras: sampling and `reasoningEffort` go in `body`.
    request: dict[str, Any] | None = None
    mode: Literal["subagent", "primary", "all"] | None = None
    hidden: bool | None = None
    color: str | None = None
    steps: int | None = None
    disabled: bool | None = None
    # Appended after the global rules, so an agent's rules win.
    permissions: list[OpenCodeRule] | None = None


def opencode_skill(
    skill: SkillSource, root: Path
) -> tuple[tuple[OwnedTree, ...], list[Diagnostic]]:
    return portable_skill("opencode", OpenCodeSkillNative, skill, root)


# OpenCode matches a shell rule against a command's raw text, so it misses a
# wrapped, quoted, or looped command, and a file rule against a path relative
# to the session directory, so one pattern needs several spellings. Its shell,
# read and edit rules therefore only ask, and shell-unwrap's bundled plugin
# answers each ask with the decision of its binary, one directory above it,
# under the rules beside that binary.
UNWRAP_PLUGIN = UNWRAP_SOURCE / "dist/opencode/shell-unwrap.js"
UNWRAP_PLUGIN_NAME = "shell-unwrap.js"


def _opencode_server(fields: dict[str, Any]) -> dict[str, Any]:
    """OpenCode's native server shape: one command array, `environment`."""
    if "url" in fields:
        return {"type": "remote", "url": fields["url"]}
    return {
        "type": "local",
        "command": [fields["command"], *fields.get("args", ())],
        **({"environment": fields["env"]} if "env" in fields else {}),
    }


def _permissions(
    sources: SourceBundle,
    config: Path,
    servers: list[tuple[McpServerSource, dict[str, Any]]],
) -> tuple[NativeValue, ...]:
    # An MCP tool's action is `<server>_<tool>`, apart from every built-in one.
    mcp = [
        {"action": f"{server}_{tool}", "resource": "*", "effect": decision}
        for server, tool, decision in mcp_tool_decisions(servers)
    ]
    if not (permissions := sources.permissions):
        return (NativeValue("opencode", config, ("permissions",), mcp),) if mcp else ()
    # The plugin decides every shell command, and every read and edit by the
    # path rules; `edit` also gates OpenCode's write and patch tools. Each
    # catch-all asks, so the install fails closed without the plugin, and a
    # later rule of an agent or session still allows what the path rules do
    # not decide.
    rules = [
        {"action": action, "resource": "*", "effect": "ask"}
        for action in ("shell", "read", "edit")
    ]
    rules += [
        {"action": tool, "resource": "*", "effect": decision}
        for tool in ("webfetch", "websearch")
        if (decision := permissions.tools.get(tool))
    ]
    # The plugin also decides each external directory OpenCode names, over
    # OpenCode's own `*: ask` default and built-in allows (tool output, tmp,
    # config). A command OpenCode cannot analyze asks for `*`, which no path
    # rule can judge, so an allow of every directory lands as a rule.
    if permissions.workspace.unmatched == "allow":
        rules.append(
            {"action": "external_directory", "resource": "*", "effect": "allow"}
        )
    return (NativeValue("opencode", config, ("permissions",), rules + mcp),)


def _validate_patch(patch: NativePatch) -> None:
    for operation in patch.operations:
        # OpenCode applies the V1 `/permission` map ahead of the native list,
        # so no patch may write it. Contributions append after every generated
        # rule; command policy has one writer, so none of them may be a shell
        # rule.
        if touches(operation.pointer, ("permission",)):
            pointer = display_pointer(operation.pointer)
            raise PatchError(f"opencode patch cannot touch {pointer}; use /permissions")
        if touches(operation.pointer, ("permissions",)) and not (
            operation.kind == "extend"
            and operation.pointer == ("permissions",)
            and all(
                not fnmatch.fnmatchcase("shell", rule.get("action", ""))
                for rule in operation.value
            )
        ):
            raise PatchError(
                "opencode patch may only extend /permissions, and never "
                "with shell rules"
            )


def _emit_agents(em: Emitter, sources: SourceBundle) -> None:
    for item in em.resolve(sources.agents, OpenCodeAgentNative):
        agent, native = item.source, item.native
        effort = agent.effort
        native_body = (item.block.native.get("request") or {}).get("body") or {}
        policy = em.model_policy(
            sources,
            item,
            ("model",),
            effort=None,
            also=(
                ("request.body.reasoningEffort",)
                if "reasoningEffort" in native_body or agent.effort
                else ()
            ),
        )
        if policy is not None:
            native = native.model_copy(update={"model": policy.model})
            effort = policy.effort
        if agent.deny:
            denied = [
                OpenCodeRule(action=OPENCODE_AGENT_TOOLS[entry], effect="deny")
                for entry in agent.deny
            ]
            native = native.model_copy(
                update={"permissions": [*denied, *(native.permissions or [])]}
            )
        canonical = {"description": agent.description}
        if agent.color:
            canonical["color"] = PORTABLE_COLORS.get(agent.color, agent.color)
        meta = em.meta(agent.path, canonical, native, item.raw)
        # The provider receives `request.body`, where OpenCode's own v1
        # migration also puts a top-level `reasoningEffort`.
        if effort:
            request = dict(meta.get("request") or {})
            request["body"] = {"reasoningEffort": effort, **request.get("body", {})}
            meta["request"] = request
        # Checked after the merge because a portable `color` reaches this
        # frontmatter too, and only a native override replaces it.
        if (color := meta.get("color")) is not None and not _opencode_color(color):
            em.error(
                f"agent color {color!r} is not an OpenCode color; use "
                f"#RRGGBB or one of {sorted(PORTABLE_COLORS)}",
                agent.path,
            )
        em.file(f"agents/{agent.path.name}", markdown(meta, agent.body))


def compile_opencode(ctx: SyncContext, sources: SourceBundle) -> Plan:
    em = Emitter(
        ctx,
        "opencode",
        "OpenCode",
        ctx.home / ".config" / "opencode",
        {"rules": "file", "skills": "dir", "commands": "file", "agents": "file"},
        {"opencode": ("opencode.json", "opencode")},
    )
    root = em.root
    sources = with_skill_scripts(sources, "opencode", root, ctx.home)
    globals_ = em.resolve(sources.globals[:1])
    rules_ = em.resolve(sources.rules)
    for item in globals_:
        em.file("AGENTS.md", instructions(item.source))
    for item in rules_:
        em.file(f"rules/{item.source.stem}.md", instructions(item.source))
    for skill in sources.skills:
        if applies_to(skill, "opencode") and not shared_skill(skill):
            tree, issues = opencode_skill(skill, root / "skills")
            em.diagnostics += issues
            em.trees += tree
    for item in em.resolve(sources.commands, OpenCodeCommandNative):
        command = item.source
        canonical: dict[str, Any] = {"description": command.description}
        if command.execution.agent:
            canonical["agent"] = command.execution.agent
        if command.execution.subtask:
            canonical["subagent"] = True
        meta = em.meta(command.path, canonical, item.native, item.raw)
        em.file(f"commands/{command.path.name}", markdown(meta, command.body))
    _emit_agents(em, sources)
    tools = em.folded_tools(permissions := sources.permissions)
    if permissions:
        em.file(f"plugins/{UNWRAP_PLUGIN_NAME}", UNWRAP_PLUGIN.read_bytes())
        em.files += [
            unwrap_binary(root / UNWRAP_NAME, root),
            unwrap_policy_file(root / UNWRAP_RULES, root, sources, permissions, tools),
        ]
    servers = em.mcp_servers(sources)
    em.values += _permissions(sources, root / "opencode.json", servers)
    for server, fields in servers:
        em.set_each(
            "opencode",
            ("mcp", "servers", server.id),
            {
                **_opencode_server(fields),
                # `enabled` is the legacy `mcp/<id>` key; `mcp/servers` ignores it.
                **({} if server.enabled else {"disabled": True}),
            },
        )
    if rules_:
        rules_glob = f"~/{(root / 'rules').relative_to(ctx.home).as_posix()}/*.md"
        em.set("opencode", ("instructions",), [rules_glob])
    _validate_patch(em.patches["opencode"])
    return em.plan()
