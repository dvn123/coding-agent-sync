import json
import re
import shlex
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from ..models import SyncContext
from ..output.patches import (
    Operation,
    Patch,
    PatchError,
    apply_operations,
    contributes_to_generated,
    display_pointer,
    touches,
)
from ..output.plan import Diagnostic, NativePatch, OwnedFile, Plan
from ..sources import (
    AgentSource,
    AgentTool,
    Decision,
    Effort,
    McpServerSource,
    PermissionSource,
    PermissionTool,
    SourceBundle,
    StrictModel,
)
from .permissions import (
    CLAUDE_TOOL_PATTERNS,
    UNWRAP_HOOK_PATH,
    bucket_entries,
    bucket_patterns,
    claude_path,
    denied_paths,
    glob_variants,
    literal_directories,
    pre_tool_hook,
    secret_name_variants,
    tool_patterns,
    unwrap_binary,
    unwrap_command,
    unwrap_peeled_prefixes,
    unwrap_reasons_file,
    unwrap_rules,
    unwrap_unavailable,
)
from .support import (
    Emitter,
    command_tree,
    instructions,
    markdown,
    mcp_tool_decisions,
    skill_fields,
    skill_tree,
    with_skill_scripts,
)


class ClaudeSkillNative(StrictModel):
    name: str | None = None
    description: str | None = None
    paths: list[str] | None = None
    disable_model_invocation: bool | None = Field(
        None,
        serialization_alias="disable-model-invocation",
        validation_alias=AliasChoices(
            "disable-model-invocation", "disable_model_invocation"
        ),
    )
    when_to_use: str | None = None
    argument_hint: str | None = Field(None, alias="argument-hint")
    arguments: list[str] | None = None
    user_invocable: bool | None = Field(None, alias="user-invocable")
    allowed_tools: list[str] | None = Field(None, alias="allowed-tools")
    disallowed_tools: list[str] | None = Field(None, alias="disallowed-tools")
    model: str | None = None
    effort: str | None = None
    context: str | None = None
    agent: str | None = None
    # Only with `context: fork`: the fork reports back as a task notification.
    background: bool | None = None
    # Same shape as settings.json `hooks`, registered while the skill is active.
    hooks: dict[str, Any] | None = None
    shell: str | None = None
    license: str | None = None
    metadata: dict[str, Any] | None = None


CLAUDE_MCP_WILDCARD = "mcp__*"
CLAUDE_AGENT_TOOL = re.compile(
    r"[A-Z][A-Za-z0-9]*|mcp__[\w.-]+(?:__(?:[\w.-]+|\*))?", re.ASCII
)


def _tool_entries(value: str | list[str]) -> list[str]:
    """Claude accepts a comma-separated string or a list in either tool field."""
    items = value.split(",") if isinstance(value, str) else value
    return [item.strip() for item in items]


class ClaudeAgentNative(StrictModel):
    # `model` also takes any full model ID, so only these sets are closed.
    name: str | None = None
    description: str | None = None
    tools: str | list[str] | None = None
    disallowed_tools: str | list[str] | None = Field(None, alias="disallowedTools")
    effort: Effort | None = None
    background: bool | None = None
    color: str | None = None
    model: str | None = None
    permission_mode: (
        Literal[
            "default",
            "acceptEdits",
            "auto",
            "dontAsk",
            "bypassPermissions",
            "plan",
            "manual",
        ]
        | None
    ) = Field(None, alias="permissionMode")
    max_turns: int | None = Field(None, alias="maxTurns")
    isolation: Literal["worktree", "remote"] | None = None
    memory: Literal["user", "project", "local"] | None = None
    initial_prompt: str | None = Field(None, alias="initialPrompt")
    skills: list[str] | None = None
    # Server names from the user's config, or inline server definitions.
    mcp_servers: list[str | dict[str, Any]] | None = Field(None, alias="mcpServers")
    hooks: dict[str, Any] | None = None
    auto_compact_window: int | None = Field(None, alias="autoCompactWindow", gt=0)
    omit_claude_md: bool | None = Field(None, alias="omitClaudeMd")
    # An agent type spawned beside this one to watch its activity.
    observer: str | None = None
    observer_message: str | None = Field(None, alias="observerMessage")
    observe_subagents: bool | None = Field(None, alias="observeSubagents")

    @field_validator("tools", "disallowed_tools")
    @classmethod
    def _validate_tool_names(
        cls, value: str | list[str] | None, info: ValidationInfo
    ) -> str | list[str] | None:
        if value is None:
            return value
        denylist = info.field_name == "disallowed_tools"
        entries = _tool_entries(value)
        if not denylist and not entries:
            raise ValueError("tools must not be empty; omit it to inherit every tool")
        for entry in entries:
            if entry == "inherit":
                raise ValueError(
                    "tools does not accept `inherit`; omit the field to inherit "
                    "every tool available to subagents (`inherit` is a `model` value)"
                )
            if entry == CLAUDE_MCP_WILDCARD and denylist:
                continue
            if not CLAUDE_AGENT_TOOL.fullmatch(entry):
                raise ValueError(
                    f"{info.field_name} entry {entry!r} is not a tool name; expected "
                    f"an exact name such as `Read`, `mcp__<server>`, or "
                    f"`mcp__<server>__*`"
                    + (f", or `{CLAUDE_MCP_WILDCARD}`" if denylist else "")
                )
        return value

    @model_validator(mode="after")
    def _validate_tools_resolve(self) -> ClaudeAgentNative:
        if self.tools is None:
            return self
        denied = set(_tool_entries(self.disallowed_tools or []))
        if denied and not set(_tool_entries(self.tools)) - denied:
            raise ValueError(
                "every tools entry is also in disallowedTools, so the agent would "
                "resolve to zero tools and fail to launch"
            )
        return self


# The Claude tools each portable agent `deny` entry removes.
CLAUDE_AGENT_TOOLS: dict[AgentTool, tuple[str, ...]] = {
    "shell": ("Bash",),
    "edit": ("Edit", "Write", "NotebookEdit"),
    "webfetch": ("WebFetch",),
    "websearch": ("WebSearch",),
    "delegate": ("Agent",),
}


def _agent_meta(
    agent: AgentSource,
    native: ClaudeAgentNative,
    policy: object | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": agent.name, "description": agent.description}
    if native.tools is not None:
        meta["tools"] = native.tools
    disallowed = [tool for entry in agent.deny for tool in CLAUDE_AGENT_TOOLS[entry]]
    if native.disallowed_tools is not None:
        disallowed += _tool_entries(native.disallowed_tools)
    if disallowed:
        meta["disallowedTools"] = list(dict.fromkeys(disallowed))
    if agent.effort and policy is None:
        meta["effort"] = agent.effort
    if agent.background:
        meta["background"] = True
    if agent.color:
        meta["color"] = agent.color
    return meta


def shell_entries(permissions: PermissionSource) -> Iterator[tuple[str, str, str]]:
    """Claude's hook is shell-unwrap's, so a guard needs no copy behind a
    wrapper the hook sees through; those include every wrapper Claude peels
    itself."""
    return bucket_entries(permissions, glob_variants, unwrap_peeled_prefixes())


# Claude matches an allow only against a flat command, peels `xargs` only bare,
# and never shows the model a deny rule's reason. shell-unwrap's PreToolUse
# hook judges every command zsh will run, with its run-time parts as any text:
# it allows a command only when an allow covers every value and no guard may
# match, and denies or asks when a deny or ask matches every value, with the
# deny's reason. Claude still applies its own deny and ask rules after a hook
# allow. When it cannot run, it asks, since the rules leave `xargs` with
# options to it.


# Printed when the hook cannot run. The deny rules leave `xargs` with
# options to the hook, so its absence must not pass a command silently, except
# in bypass permissions mode, which still shows a hook's ask.
def _unwrap_hook(script: Path) -> dict[str, Any]:
    command = unwrap_command(
        shlex.quote(script.as_posix()),
        "claude",
        unwrap_unavailable("ask"),
        silent_in_bypass=True,
    )
    # Monitor runs its command in the Bash tool's shell under the Bash rules.
    return pre_tool_hook("Bash|Monitor", command)


def unwrap_policy_file(
    path: Path,
    manifest_root: Path,
    sources: SourceBundle,
    tools: Mapping[PermissionTool, Decision],
) -> OwnedFile:
    """The `shell-unwrap.json` of a host whose whole command policy is
    shell-unwrap: Claude's permission set, whose decisions it already makes,
    with the denies' reasons and the policy."""
    permissions = sources.permissions
    assert permissions is not None
    rules = {
        pointer[1]: value
        for pointer, value in permission_values(
            sources, tools, {"allow": [], "ask": [], "deny": []}
        )
        if pointer[0] == "permissions"
    }
    return unwrap_rules(path, manifest_root, rules, permissions, shell_entries)


def permission_values(
    sources: SourceBundle,
    tools: Mapping[PermissionTool, Decision],
    mcp: Mapping[Decision, list[str]],
) -> tuple[tuple[tuple[str, ...], Any], ...]:
    if not (permissions := sources.permissions):
        return tuple(
            (("permissions", decision), rules)
            for decision, rules in mcp.items()
            if rules
        )
    buckets = bucket_patterns(shell_entries(permissions))
    workspace = permissions.workspace
    # Claude has no unmatched-command setting, so an allow lands as the bare
    # tool rule; the deny rules still outrank it.
    allow = [
        *(["Bash"] if permissions.unmatched == "allow" else []),
        *(f"Bash({pattern})" for pattern in buckets["allow"]),
        *tool_patterns(tools, CLAUDE_TOOL_PATTERNS, "allow"),
        *mcp["allow"],
    ]
    # `Read(**)` and `Edit(**)` anchor at the cwd. Reads in the extra
    # directories need no rule; edits there, and anything elsewhere once
    # `workspace.unmatched` allows it, do.
    if tools.get("read") == "allow" and workspace.unmatched == "allow":
        allow.append("Read(//**)")
    if tools.get("edit") == "allow":
        allow.extend(
            ["Edit(//**)"]
            if workspace.unmatched == "allow"
            else [f"Edit({claude_path(directory)}/**)" for directory in workspace.allow]
        )
    deny = [
        f"Bash({pattern})"
        for pattern in (
            *buckets["deny"],
            *secret_name_variants(permissions.secret_names),
        )
    ] + [
        f"{operation}({claude_path(path)})"
        for path in denied_paths(permissions)
        for operation in ("Read", "Edit")
    ]
    values: list[tuple[tuple[str, ...], Any]] = [
        (("permissions", "allow"), allow),
        (
            ("permissions", "ask"),
            [f"Bash({pattern})" for pattern in buckets["ask"]]
            + list(tool_patterns(tools, CLAUDE_TOOL_PATTERNS, "ask"))
            # An ask directory stays out of additionalDirectories; its ask rules
            # outrank the broader `Read(//**)` and `Edit(//**)` allows.
            + [
                f"{operation}({claude_path(directory)}/**)"
                for directory in workspace.ask
                for operation in ("Read", "Edit")
            ]
            + [f"Edit({claude_path(directory)}/**)" for directory in workspace.edit_ask]
            + mcp["ask"],
        ),
    ]
    deny += [*tool_patterns(tools, CLAUDE_TOOL_PATTERNS, "deny"), *mcp["deny"]]
    if deny:
        values.append((("permissions", "deny"), deny))
    if directories := literal_directories(permissions.workspace):
        values.append((("permissions", "additionalDirectories"), directories))
    # `unmatched: sandbox` turns the sandbox on and lets a sandboxed command run
    # unasked; leaving the sandbox goes through the rules above, so only an
    # allow rule lets a command out without a prompt.
    if permissions.unmatched == "sandbox":
        values += [
            (("sandbox", "enabled"), True),
            (("sandbox", "autoAllowBashIfSandboxed"), True),
        ]
    # The deny above only stops a command that names the variable; the sandbox
    # also unsets it, so `env` cannot print it either.
    if permissions.secret_names:
        values.append(
            (
                ("sandbox", "credentials", "envVars"),
                [{"name": name, "mode": "deny"} for name in permissions.secret_names],
            )
        )
    return tuple(values)


def _claude_server(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "http" if "url" in fields else "stdio", **fields}


def _optional_servers(
    patch: NativePatch,
    servers: list[tuple[McpServerSource, dict[str, Any]]],
    root: Path,
) -> tuple[NativePatch, list[OwnedFile], list[Diagnostic]]:
    """Each disabled server as `<root>/mcp/<id>.json`, which a session loads
    with `claude --mcp-config`; Claude Code has no user-level off switch, only
    a per-project one.

    The file keeps the `mcpServers/<id>` shape of `.claude.json`, so a
    `claude-mcp` patch operation inside that entry, such as an auth header,
    applies to the file instead.
    """
    ids = {server.id for server, _ in servers}

    def owner(pointer: tuple[str, ...]) -> str | None:
        match pointer:
            case ("mcpServers", server_id, _, *_) if server_id in ids:
                return server_id
            case _:
                return None

    routed: dict[str, list[Operation]] = {server_id: [] for server_id in ids}
    kept: list[Operation] = []
    for operation in patch.operations:
        server_id = owner(operation.pointer)
        (kept if server_id is None else routed[server_id]).append(operation)
    files: list[OwnedFile] = []
    diagnostics: list[Diagnostic] = []
    for server, fields in servers:
        entry = _claude_server(fields)
        document: dict[str, Any] = {"mcpServers": {server.id: entry}}
        operations = tuple(routed[server.id])
        # The rule the writer applies to `.claude.json` (`writer._validate_plan`).
        overlapping = sorted(
            display_pointer(operation.pointer)
            for operation in operations
            for key, value in entry.items()
            if touches(operation.pointer, pointer := ("mcpServers", server.id, key))
            and not contributes_to_generated(operation, pointer, value)
        )
        if overlapping:
            diagnostics.append(
                Diagnostic(
                    "error",
                    f"Overlapping native pointers: {', '.join(overlapping)}",
                    patch.source,
                )
            )
            continue
        try:
            apply_operations(document, Patch(operations))
        except PatchError as exc:
            diagnostics.append(Diagnostic("error", str(exc), patch.source))
            continue
        files.append(
            OwnedFile(
                root / "mcp" / f"{server.id}.json",
                (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode(),
                root / "mcp",
            )
        )
    # Deleting the whole entry also clears what a patch wrote there while the
    # server was registered, which would otherwise be left as a broken stub.
    kept.extend(
        Operation("delete", ("mcpServers", server_id)) for server_id in sorted(ids)
    )
    return (
        NativePatch(patch.target, patch.path, tuple(kept), patch.source),
        files,
        diagnostics,
    )


def compile_claude(ctx: SyncContext, sources: SourceBundle) -> Plan:
    em = Emitter(
        ctx,
        "claude",
        "Claude",
        ctx.home / ".claude",
        {"rules": "file", "skills": "dir", "agents": "file", "mcp": "file"},
        {
            "claude": ("settings.json", "claude-settings"),
            "claude-mcp": (ctx.home / ".claude.json", "claude-mcp"),
        },
    )
    root = em.root
    sources = with_skill_scripts(sources, "claude", root, ctx.home)
    for item in em.resolve(sources.globals[:1]):
        em.file("CLAUDE.md", instructions(item.source))
    for item in em.resolve(sources.rules):
        em.file(f"rules/{item.source.stem}.md", instructions(item.source))
    for item in em.resolve(sources.skills, ClaudeSkillNative):
        skill = item.source
        fields = skill_fields(
            skill, "license", "metadata", "paths", "disable-model-invocation"
        )
        meta = em.meta(skill.path, fields, item.native, item.raw)
        em.trees.append(skill_tree(skill, root / "skills", meta))
    # Claude merged commands into skills: a skill answers the same `/name` and
    # takes the same frontmatter.
    for item in em.commands_as_skills(sources, ClaudeSkillNative):
        command = item.source
        canonical = {"name": command.stem, "description": command.description}
        if command.execution.agent:
            canonical["agent"] = command.execution.agent
        if command.execution.subtask:
            canonical["context"] = "fork"
        meta = em.meta(command.path, canonical, item.native, item.raw)
        em.trees.append(command_tree(command, root / "skills", meta))
    for item in em.resolve(sources.agents, ClaudeAgentNative):
        agent, native = item.source, item.native
        policy = em.model_policy(sources, item, ("model", "effort"))
        if policy is not None:
            native = native.model_copy(
                update={"model": policy.model or "inherit", "effort": policy.effort}
            )
        meta = em.meta(
            agent.path,
            _agent_meta(agent, native, policy),
            # The portable deny list and the native one land as one list.
            native.model_copy(update={"disallowed_tools": None}),
            item.raw,
        )
        em.file(f"agents/{agent.path.name}", markdown(meta, agent.body))
    permissions = sources.permissions
    tools = em.folded_tools(permissions)
    script = root / UNWRAP_HOOK_PATH
    if permissions:
        em.files.append(unwrap_binary(script, root))
        em.files.extend(unwrap_reasons_file(root, permissions, shell_entries))
    servers = em.mcp_servers(sources)
    mcp_rules: dict[Decision, list[str]] = {"allow": [], "ask": [], "deny": []}
    # A disabled server's rules stay, so a session that loads it keeps them.
    for server, tool, decision in mcp_tool_decisions(servers):
        mcp_rules[decision].append(f"mcp__{server}__{tool}")
    for pointer, value in permission_values(sources, tools, mcp_rules):
        em.set("claude", pointer, value)
    if permissions:
        em.set("claude", ("hooks", "PreToolUse"), [_unwrap_hook(script)])
    for server, fields in servers:
        if server.enabled:
            em.set_each("claude-mcp", ("mcpServers", server.id), _claude_server(fields))
    if optional := [item for item in servers if not item[0].enabled]:
        em.patches["claude-mcp"], files, issues = _optional_servers(
            em.patches["claude-mcp"], optional, root
        )
        em.files += files
        em.diagnostics += issues
    return em.plan()
