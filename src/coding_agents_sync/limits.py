"""Portable fields a target cannot represent.

A source that uses one must acknowledge the loss by listing the field in
`targets.<target>.omit`, and an omit no limitation asks for is an error. Each
limitation's `probe` names the negative live probe, in the separate
coding-agent-capabilities project, that shows the target still lacks the
feature: when that probe fails, its report names the limitation for removal.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .sources import (
    AgentSource,
    CommandSource,
    PermissionSource,
    ToolName,
)


@dataclass(frozen=True, slots=True)
class Limitation:
    target: ToolName
    source: type
    field: str
    reason: str
    used: Callable[[Any], bool]
    probe: str

    @property
    def id(self) -> str:
        return f"{self.target}.{self.source.__name__}.{self.field}"


def _delegated(command: CommandSource) -> bool:
    return bool(command.execution.agent or command.execution.subtask)


def _codex_gated(permissions: PermissionSource) -> bool:
    """A tool decision Codex cannot carry: everything but allow, and a websearch
    deny, which disables the tool."""
    return any(
        decision != "allow" and (tool, decision) != ("websearch", "deny")
        for tool, decision in permissions.tools.items()
    )


def _directories(permissions: PermissionSource) -> bool:
    workspace = permissions.workspace
    return bool(
        workspace.allow
        or workspace.ask
        or workspace.deny
        or workspace.edit_ask
        or workspace.unmatched != "ask"
    )


def antigravity_path(pattern: str, home: Path) -> str | None:
    """A path pattern as an Antigravity file rule's target, an exact path or a
    directory covering everything below it, or None when it needs a glob:
    Antigravity matches none (`antigravity.file-globs`)."""
    path = pattern.removesuffix("/**")
    if path.startswith("~/"):
        path = (home / path.removeprefix("~/")).as_posix()
    if not path.startswith("/") or any(character in path for character in "*?["):
        return None
    return path


def _antigravity_globbed(permissions: PermissionSource) -> bool:
    workspace = permissions.workspace
    return any(
        antigravity_path(pattern, Path("/")) is None
        for pattern in (
            *permissions.secret_paths,
            *workspace.allow,
            *workspace.ask,
            *workspace.deny,
            *workspace.edit_ask,
        )
    )


LIMITATIONS = (
    Limitation(
        "antigravity",
        PermissionSource,
        "secret_paths",
        "Antigravity file rules match an exact path or a directory, never a "
        "glob, so a `**/` or wildcard path reaches only the shell guards.",
        _antigravity_globbed,
        probe="antigravity.file-globs",
    ),
    Limitation(
        "antigravity",
        PermissionSource,
        "tools",
        "Antigravity has no permission action for web search.",
        lambda permissions: permissions.tools.get("websearch", "allow") != "allow",
        probe="antigravity.web-search-gate",
    ),
    Limitation(
        "antigravity",
        CommandSource,
        "execution",
        "Antigravity skills have no delegated execution.",
        _delegated,
        probe="antigravity.skill-execution",
    ),
    Limitation(
        "antigravity",
        AgentSource,
        "effort",
        "Antigravity agent files have no effort field.",
        lambda agent: agent.effort is not None,
        probe="antigravity.agent-effort",
    ),
    Limitation(
        "codex",
        CommandSource,
        "execution",
        "Codex skills have no delegated execution.",
        _delegated,
        probe="codex.skill-execution",
    ),
    Limitation(
        "codex",
        AgentSource,
        "background",
        "Codex agent roles have no background field.",
        lambda agent: agent.background,
        probe="codex.agent-background",
    ),
    Limitation(
        "codex",
        AgentSource,
        "deny",
        "A Codex role keeps its parent's sandbox, web search, and spawn depth; "
        "only its shell tool can be turned off.",
        lambda agent: bool(set(agent.deny) - {"shell"}),
        probe="codex.agent-tool-gates",
    ),
    Limitation(
        "codex",
        PermissionSource,
        "tools",
        "Codex allows every tool and has no per-tool ask or deny channel; only "
        "web search can be turned off.",
        _codex_gated,
        probe="codex.tool-gates",
    ),
    Limitation(
        "codex",
        PermissionSource,
        "workspace.ask",
        "Codex has no directory ask channel.",
        lambda permissions: bool(permissions.workspace.ask),
        probe="codex.workspace-ask",
    ),
    Limitation(
        "codex",
        PermissionSource,
        "unmatched",
        "`on-request`, the only approval policy that asks, runs an unlisted "
        "command in the sandbox; Codex retired `untrusted`.",
        lambda permissions: permissions.unmatched == "allow",
        probe="codex.unmatched-ask",
    ),
    Limitation(
        "opencode",
        AgentSource,
        "background",
        "OpenCode agents have no background field.",
        lambda agent: agent.background,
        probe="opencode.agent-background",
    ),
    Limitation(
        "pi",
        CommandSource,
        "execution",
        "Pi prompt templates expand into the current session; they cannot "
        "name an agent or run as a subtask.",
        _delegated,
        probe="pi.prompt-execution",
    ),
    Limitation(
        "pi",
        PermissionSource,
        "tools",
        "Pi has no built-in web tools, so a webfetch or websearch decision "
        "other than allow has nothing to gate.",
        lambda permissions: any(
            decision != "allow"
            for tool, decision in permissions.tools.items()
            if tool in {"webfetch", "websearch"}
        ),
        probe="pi.web-tools",
    ),
)


def required_omissions(source: Any, target: ToolName) -> dict[str, str]:
    """The omits `source` owes `target` for the portable fields it uses, each
    with the reason the target loses it."""
    return {
        limitation.field: limitation.reason
        for limitation in LIMITATIONS
        if limitation.target == target
        and isinstance(source, limitation.source)
        and limitation.used(source)
    }
