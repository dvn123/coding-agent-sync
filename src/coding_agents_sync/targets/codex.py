import shlex
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import tomlkit
import yaml
from pydantic import ConfigDict, Field

from ..io import safe_load_yaml
from ..ir import applies_to, resolve
from ..models import SyncContext
from ..output.plan import Diagnostic, OwnedTree, Plan
from ..sources import (
    AgentSource,
    PermissionSource,
    SkillSource,
    SourceBundle,
    StrictModel,
)
from .claude import unwrap_policy_file
from .permissions import (
    UNWRAP_HOOK_PATH,
    fold_edit_write,
    literal_directories,
    pre_tool_hook,
    unwrap_binary,
    unwrap_command,
    unwrap_unavailable,
)
from .support import (
    Emitter,
    Servers,
    bundled_files,
    frontmatter,
    instructions,
    markdown,
    mcp_tool_decisions,
    shared_skill,
    skill_fields,
    with_skill_scripts,
)


class CodexPrefixRule(StrictModel):
    # A list token is a set of alternatives for that position.
    pattern: list[str | Annotated[list[str], Field(min_length=1)]] = Field(min_length=1)
    decision: Literal["allow", "prompt", "forbidden"] = "allow"
    justification: str | None = None


class CodexRuleNative(StrictModel):
    rules: list[CodexPrefixRule] = Field(default_factory=list)


class CodexPermissionNative(StrictModel):
    # BUILT_IN_PERMISSION_PROFILE_* in codex-rs/protocol/src/models.rs. Unset
    # selects the compiled profile, which stays defined either way.
    default_permissions: (
        Literal[":read-only", ":workspace", ":danger-full-access"] | None
    ) = None


class CodexSkillInterface(StrictModel):
    display_name: str | None = None
    short_description: str | None = None
    icon_small: str | None = None
    icon_large: str | None = None
    brand_color: str | None = None
    default_prompt: str | None = None


class CodexSkillPolicy(StrictModel):
    allow_implicit_invocation: bool | None = None
    products: list[Literal["chatgpt", "codex", "atlas"]] | None = None


class CodexSkillTool(StrictModel):
    type: Literal["mcp"] = "mcp"
    value: str = Field(min_length=1)
    description: str | None = None
    transport: Literal["stdio", "streamable_http"] | None = None
    command: str | None = None
    url: str | None = None


class CodexSkillDependencies(StrictModel):
    tools: list[CodexSkillTool] = Field(default_factory=list)


class CodexSkillMetadata(StrictModel):
    interface: CodexSkillInterface | None = None
    policy: CodexSkillPolicy | None = None
    dependencies: CodexSkillDependencies | None = None


class CodexSkillNative(StrictModel):
    name: str | None = None
    description: str | None = None
    license: str | None = None
    metadata: dict[str, Any] | None = None
    allowed_tools: list[str] | None = Field(None, alias="allowed-tools")
    openai: CodexSkillMetadata | None = None


# SandboxMode in codex-rs/protocol/src/config_types.rs. `external-sandbox`
# is excluded: that enum is SandboxModeRequirement, which config.toml rejects.


class CodexAgentFeatures(StrictModel):
    shell_tool: Literal[False] | None = None
    apps: Literal[False] | None = None
    plugins: Literal[False] | None = None
    memories: Literal[False] | None = None
    request_permissions_tool: Literal[False] | None = None


class CodexAgentSkill(StrictModel):
    path: str = Field(min_length=1)
    enabled: Literal[False] = False


class CodexBundledSkills(StrictModel):
    enabled: Literal[False] = False


class CodexAgentSkills(StrictModel):
    config: list[CodexAgentSkill] = Field(default_factory=list)
    bundled: CodexBundledSkills | None = None
    include_instructions: Literal[False] | None = None


class CodexAgentNative(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None = None
    description: str | None = None
    developer_instructions: str | None = None
    model: str | None = None
    # Not validated: the ReasoningEffort enum ends in Custom(String) for
    # "a model-defined effort value that this client does not know yet", so
    # the accepted set is deliberately open.
    model_reasoning_effort: str | None = None
    model_reasoning_summary: Literal["auto", "concise", "detailed", "none"] | None = (
        None
    )
    model_verbosity: Literal["low", "medium", "high"] | None = None
    personality: Literal["none", "friendly", "pragmatic"] | None = None
    # A model catalog tier id, `fast` and `flex` among them; the set is open.
    service_tier: str | None = None
    features: CodexAgentFeatures | None = None
    skills: CodexAgentSkills | None = None
    nickname_candidates: list[str] | None = None


def codex_skill(
    skill: SkillSource, root: Path
) -> tuple[tuple[OwnedTree, ...], list[Diagnostic]]:
    """The skill's tree below `root`, if its native block validates."""
    resolved, diagnostics = resolve("codex", [skill], CodexSkillNative)
    if not resolved:
        return (), diagnostics
    native = resolved[0].native
    meta, issues = frontmatter(
        skill.path,
        skill_fields(skill, "license", "metadata"),
        native.model_copy(update={"openai": None}),
        resolved[0].raw,
    )
    diagnostics.extend(issues)
    try:
        tree = _tree(
            skill.source_dir.name,
            skill.body,
            root,
            meta,
            native.openai,
            explicit_only=skill.disable_model_invocation,
            source_dir=skill.source_dir,
        )
    except (ValueError, yaml.YAMLError) as exc:
        return (), [*diagnostics, Diagnostic("error", str(exc), skill.path)]
    return (tree,), diagnostics


def _tree(
    directory: str,
    body: str,
    root: Path,
    meta: dict[str, Any],
    openai: CodexSkillMetadata | None,
    *,
    explicit_only: bool,
    source_dir: Path | None = None,
) -> OwnedTree:
    files, executables = bundled_files(source_dir) if source_dir else ({}, frozenset())
    if explicit_only or openai is not None:
        metadata_path = Path("agents/openai.yaml")
        metadata = safe_load_yaml(files.get(metadata_path, b"{}"))
        if not isinstance(metadata, dict):
            raise ValueError("agents/openai.yaml must contain a mapping")
        for section, fields in (
            openai.model_dump(exclude_none=True).items() if openai else ()
        ):
            existing = metadata.setdefault(section, {})
            if not isinstance(existing, dict):
                raise ValueError(f"agents/openai.yaml {section} must contain a mapping")
            existing.update(fields)
        if explicit_only:
            policy = metadata.setdefault("policy", {})
            if not isinstance(policy, dict):
                raise ValueError("agents/openai.yaml policy must contain a mapping")
            policy["allow_implicit_invocation"] = False
        files[metadata_path] = yaml.safe_dump(
            metadata, sort_keys=False, allow_unicode=True
        ).encode()

    files[Path("SKILL.md")] = markdown(meta, body)
    return OwnedTree(
        root / directory,
        tuple(sorted(files.items())),
        root,
        executables=executables,
    )


def _rule_text(rules: list[tuple[str, CodexPrefixRule]]) -> bytes | None:
    if not rules:
        return None
    lines = ["# Generated by coding-agents sync"]

    def quoted(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def listed(values: list[str]) -> str:
        return "[" + ", ".join(quoted(value) for value in values) + "]"

    def token(value: str | list[str]) -> str:
        return quoted(value) if isinstance(value, str) else listed(value)

    def order(item: tuple[str, CodexPrefixRule]) -> tuple[Any, ...]:
        source, rule = item
        tokens = [
            (value,) if isinstance(value, str) else tuple(value)
            for value in rule.pattern
        ]
        return (source, tokens)

    for _, rule in sorted(rules, key=order):
        pattern = "[" + ", ".join(token(item) for item in rule.pattern) + "]"
        args = [f"pattern={pattern}", f"decision={quoted(rule.decision)}"]
        if rule.justification:
            args.append(f"justification={quoted(rule.justification)}")
        lines.append(f"prefix_rule({', '.join(args)})")
    return ("\n".join(lines) + "\n").encode()


CODEX_DECISIONS: dict[str, Literal["prompt", "forbidden"]] = {
    "ask": "prompt",
    "deny": "forbidden",
}


def _command_rules(
    permissions: PermissionSource | None, home: Path
) -> tuple[list[tuple[str, CodexPrefixRule]], list[Diagnostic]]:
    """Lower the ask and deny buckets to `prompt` and `forbidden` prefix rules.

    Codex matches one flat argv by literal prefix, with no wildcard, so a rule
    projects as its head and each tail appended directly, bare and behind any
    declared wrapper. The option-hole and tail-after-arguments spellings fall to
    Codex's own approval flow. Text and exact predicates have no prefix form;
    shell-unwrap's hook carries such denies (`_unwrap_hook`), and such asks
    fall to Codex's approval flow. A rule's `reason` becomes the
    `justification` Codex shows on rejection.
    Allows never project: a Codex `allow` rule runs the command outside the
    sandbox, while an unlisted command already runs inside it.

    Codex takes a list token as alternatives for one position, so the wrappers
    share one lead token, a `~/` token stands beside its absolute path, the
    other spelling agents type, and patterns that differ only in their last
    token with the same decision and reason merge into one rule.
    """
    if permissions is None:
        return [], []

    def spellings(token: str) -> tuple[str, ...]:
        if token.startswith("~/"):
            return (token, f"{home.as_posix()}/{token[2:]}")
        return (token,)

    diagnostics: list[Diagnostic] = []
    wrappers = sorted(permissions.wrappers)
    leads: list[tuple[str | tuple[str, ...], ...]] = [()]
    if wrappers:
        leads.append((wrappers[0] if len(wrappers) == 1 else tuple(wrappers),))
    lasts: dict[
        tuple[Literal["prompt", "forbidden"], str | None, tuple[Any, ...]], set[str]
    ] = {}
    dropped: list[str] = []
    for bucket, decision in CODEX_DECISIONS.items():
        for rule in getattr(permissions.commands, bucket):
            if rule.text or rule.exact:
                if bucket == "ask":
                    dropped.append(" ".join((rule.command, *rule.subcommand)))
                continue
            head = (rule.command, *rule.subcommand)
            for *stem, last in [(*head, *tail) for tail in sorted(rule.tail)] or [head]:
                spelled = tuple(
                    names[0] if len(names) == 1 else names
                    for names in map(spellings, stem)
                )
                for lead in leads:
                    key = (decision, rule.reason, (*lead, *spelled))
                    lasts.setdefault(key, set()).update(spellings(last))
    rules = [
        (
            "permissions",
            CodexPrefixRule(
                pattern=[
                    *(list(item) if isinstance(item, tuple) else item for item in stem),
                    last.pop() if len(last) == 1 else sorted(last),
                ],
                decision=decision,
                justification=reason,
            ),
        )
        for (decision, reason, stem), last in lasts.items()
    ]
    if dropped:
        diagnostics.append(
            Diagnostic(
                "warning",
                "Codex prefix rules cannot hold a text predicate or an exact "
                "match, and its hooks cannot ask, so these asks fall to its "
                f"approval flow: {', '.join(dropped)}",
                permissions.paths[0],
            )
        )
    return rules, diagnostics


# Codex prefix rules miss a wrapped, bundled, or joined spelling and hold no
# text rule. shell-unwrap's hook, a `Bash` PreToolUse command, denies a
# command inside a call when any peeled spelling of it matches a deny, text
# rules included, or when a deny matches every value zsh may run it with.
# Codex rejects an ask from a PreToolUse hook, so asks stay prefix rules. The
# hook denies when it cannot run, so the guards fail closed.
# Codex runs it only once the user trusts it in `/hooks`. The deny stands in
# for an ask, so with approval policy `never` a hook that cannot run passes.
#
# An allow has no prefix form either: a Codex allow rule runs the command
# outside the sandbox, whatever its arguments. So Codex asks the user whenever
# an allowed command must leave the sandbox. shell-unwrap's PermissionRequest
# hook answers that prompt where the rules are certain: it approves a command
# an allow covers for every value, and refuses a denied one with the reason.
# Anything else, a hook that cannot run included, leaves Codex to ask.
def _unwrap_hook(
    em: Emitter, sources: SourceBundle, permissions: PermissionSource
) -> None:
    """Both hooks, beside the binary and the rules they read."""
    script = em.root / UNWRAP_HOOK_PATH
    binary = shlex.quote(script.as_posix())
    tools, _ = fold_edit_write(permissions.tools, "Codex")
    em.files += [
        unwrap_binary(script, em.root),
        unwrap_policy_file(
            script.with_suffix(".json"), em.root, sources, permissions, tools
        ),
    ]
    deny = unwrap_command(
        binary, "codex", unwrap_unavailable("deny"), silent_in_bypass=True
    )
    em.set("codex", ("hooks", "PreToolUse"), [pre_tool_hook("Bash", deny)])
    em.set(
        "codex",
        ("hooks", "PermissionRequest"),
        [pre_tool_hook("Bash", f"{binary} codex-permission 2>/dev/null")],
    )


def _agent_toml(
    agent: AgentSource, native: CodexAgentNative, raw: Mapping[str, Any]
) -> bytes:
    values: dict[str, Any] = {
        "name": agent.name,
        "description": agent.description.strip(),
        "developer_instructions": agent.body.rstrip(),
    }
    if agent.effort:
        values["model_reasoning_effort"] = agent.effort
    values.update(native.model_dump(exclude_none=True))
    # A role's features apply to the spawned agent; its sandbox, web search,
    # and spawn depth stay the parent's, which `limits` records.
    if "shell" in agent.deny:
        values["features"] = {**values.get("features", {}), "shell_tool": False}
    overlap = set(raw) & set(values)
    if overlap:
        raise ValueError(
            "raw target fields shadow canonical or typed fields: "
            f"{', '.join(sorted(overlap))}"
        )
    values.update(raw)
    document = tomlkit.document()
    for key, value in values.items():
        document.add(key, value)
    return tomlkit.dumps(document).encode()


PROFILE = "coding-agents"
LINUX = sys.platform == "linux"
GLOB_SCAN_MAX_DEPTH = 8
RULES_FILE = Path("rules/coding-agents.rules")


def _secret_denies(home: Path, paths: tuple[str, ...]) -> dict[str, str]:
    denies: dict[str, str] = {}
    roots = Counter(path.split("/", 2)[1] for path in paths if path.startswith("~/"))
    for path in paths:
        if path.startswith("**/"):
            denies[str(home / path) if LINUX else f"/{path}"] = "deny"
            continue
        relative = path.removeprefix("~/")
        target = home / relative
        # Two literal denies below a missing directory can make bwrap mount
        # the same placeholder twice. An exact glob resolves at sandbox start.
        name = target.name
        if (
            LINUX
            and "/" in relative
            and roots[relative.partition("/")[0]] > 1
            and not any(char in relative for char in "*?[")
            and name[:1] not in "!^\\"
        ):
            target = target.with_name(f"[{name[0]}]{name[1:]}")
        denies[str(target)] = "deny"
    return denies


def _permission_profile(
    em: Emitter, permissions: PermissionSource, selected: str
) -> None:
    """Define a permissions profile that extends Codex's `:workspace` sandbox,
    and select `selected`, which is that profile unless the source names a
    built-in one.

    The profile inherits the workspace filesystem rules, denies reads of the
    secret paths and denied directories, and lets the allowed directories be
    written. Codex keeps the read denials when the user switches to another
    profile in the session. Network stays with the user's patch, at
    `/permissions/coding-agents/network`.
    """

    def absolute(path: str) -> str:
        if path.startswith("~/"):
            return str(em.ctx.home / path.removeprefix("~/"))
        return path

    # Every directory is writable when the policy allows unmatched ones;
    # otherwise only the listed ones. Deny entries hold either way.
    writable = (
        {":root": "write"}
        if permissions.workspace.unmatched == "allow"
        else {
            absolute(path): "write"
            for path in literal_directories(permissions.workspace)
        }
    )
    # Codex cannot ask, so a directory whose edits ask is read-only; a more
    # specific entry outranks the writable root around it.
    denied = (*permissions.workspace.deny, *permissions.secret_paths)
    filesystem: dict[str, Any] = {
        **writable,
        **{absolute(path): "read" for path in permissions.workspace.edit_ask},
        **{absolute(path): "deny" for path in permissions.workspace.deny},
        **_secret_denies(em.ctx.home, permissions.secret_paths),
    }
    if LINUX and any("**" in path for path in denied):
        # Bubblewrap refuses glob scans from / even with a depth cap. Cover
        # projects outside home and restart the depth budget at each project.
        filesystem["glob_scan_max_depth"] = GLOB_SCAN_MAX_DEPTH
        project = {path: "deny" for path in denied if path.startswith("**/")}
        if project:
            filesystem[":project_roots"] = project
    em.set("codex", ("default_permissions",), selected)
    em.set_each(
        "codex",
        ("permissions", PROFILE),
        {
            "description": permissions.description,
            "extends": ":workspace",
            "filesystem": filesystem,
        },
    )
    # Commands never see a secret variable; a command that names one is not
    # refused, since prefix rules cannot match text.
    if permissions.secret_names:
        em.set(
            "codex",
            ("shell_environment_policy", "exclude"),
            list(permissions.secret_names),
        )


# Codex's per-tool approval modes, which outrank the server's
# `default_tools_approval_mode`. A disabled tool is never offered.
CODEX_APPROVAL_MODES = {"allow": "approve", "ask": "prompt"}


def _mcp_tool_values(em: Emitter, servers: Servers) -> None:
    disabled: dict[str, list[str]] = {}
    for server, tool, decision in mcp_tool_decisions(servers):
        if decision == "deny":
            disabled.setdefault(server, []).append(tool)
        else:
            em.set(
                "codex",
                ("mcp_servers", server, "tools", tool, "approval_mode"),
                CODEX_APPROVAL_MODES[decision],
            )
    for server, tools in disabled.items():
        em.set("codex", ("mcp_servers", server, "disabled_tools"), tools)


def _emit_agents(em: Emitter, sources: SourceBundle) -> None:
    for item in em.resolve(sources.agents, CodexAgentNative):
        agent, native = item.source, item.native
        policy = em.model_policy(sources, item, ("model", "model_reasoning_effort"))
        if policy is not None:
            native = native.model_copy(
                update={"model": policy.model, "model_reasoning_effort": policy.effort}
            )
        try:
            content = _agent_toml(agent, native, item.raw)
        except ValueError as exc:
            em.error(str(exc), agent.path)
            continue
        em.file(f"agents/{agent.stem}.toml", content)
        if item.raw:
            em.warn("using unvalidated raw target fields", agent.path)


def compile_codex(ctx: SyncContext, sources: SourceBundle) -> Plan:
    em = Emitter(
        ctx,
        "codex",
        "Codex",
        ctx.home / ".codex",
        {"rules": "file", "skills": "dir", "agents": "file"},
        {"codex": ("config.toml", "codex")},
    )
    root = em.root
    # The allows only reach the PermissionRequest hook, which then lets a
    # skill's script leave the sandbox unasked.
    sources = with_skill_scripts(sources, "codex", root, ctx.home)
    globals_ = em.resolve(sources.globals[:1])
    # Codex has no rules directory: every rule joins the global instructions,
    # and a rule's native prefix rules join the generated rules file.
    rules_ = em.resolve(sources.rules, CodexRuleNative, raw=False)
    if texts := [item.source for item in (*globals_, *rules_)]:
        em.file("AGENTS.md", instructions(*texts))
    rules = [
        (rule.source.path.name, item) for rule in rules_ for item in rule.native.rules
    ]
    command_rules, issues = _command_rules(sources.permissions, ctx.home)
    em.diagnostics += issues
    if content := _rule_text([*rules, *command_rules]):
        em.file(RULES_FILE, content)
    for skill in sources.skills:
        if applies_to(skill, "codex") and not shared_skill(skill):
            tree, issues = codex_skill(skill, root / "skills")
            em.diagnostics += issues
            em.trees += tree
    # Codex has no custom prompts left, so a command becomes a skill that only
    # the user invokes.
    for item in em.commands_as_skills(sources, CodexSkillNative):
        command, native = item.source, item.native
        meta = em.meta(
            command.path,
            {"name": command.stem, "description": command.description},
            native.model_copy(update={"openai": None}),
            item.raw,
        )
        em.trees.append(
            _tree(
                command.stem,
                command.body,
                root / "skills",
                meta,
                native.openai,
                explicit_only=True,
            )
        )
    _emit_agents(em, sources)
    # Codex discovers skills/ and agents/*.toml itself, so config.toml carries
    # no registration for them.
    selected = PROFILE
    if permissions := sources.permissions:
        for item in em.resolve([permissions], CodexPermissionNative, raw=False):
            selected = item.native.default_permissions or PROFILE
        if permissions.unmatched == "sandbox" and selected == ":danger-full-access":
            em.error(
                "unmatched: sandbox runs unlisted commands in Codex's sandbox, "
                "which default_permissions :danger-full-access turns off",
                permissions.paths[0],
            )
    servers = em.mcp_servers(sources)
    if permissions:
        _permission_profile(em, permissions, selected)
        if permissions.tools.get("websearch") == "deny":
            em.set("codex", ("web_search",), "disabled")
    for server, fields in servers:
        em.set_each(
            "codex",
            ("mcp_servers", server.id),
            {**fields, **({} if server.enabled else {"enabled": False})},
        )
    _mcp_tool_values(em, servers)
    if permissions:
        _unwrap_hook(em, sources, permissions)
    return em.plan(also_excluded=(RULES_FILE,))
