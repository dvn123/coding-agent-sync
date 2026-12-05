"""Portable fields a target cannot represent.

A source that uses one must acknowledge the loss by listing the field in
`targets.<target>.omit`, and an omit no limitation asks for is an error. Each
limitation's `probe` names the negative live probe, in the separate
coding-agent-capabilities project, that shows the target still lacks the
feature: when that probe fails, its report names the limitation for removal.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .sources import (
    PERMISSION_TOOLS,
    AgentSource,
    CommandSource,
    Decision,
    PermissionSource,
    PermissionTool,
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


ANY: frozenset[Decision] = frozenset(("allow", "ask", "deny"))
ALLOW: frozenset[Decision] = frozenset(("allow",))
# The decisions each target can carry for each tool class, by a rule of its
# own or through shell-unwrap's hook. The `tools` limitations below and the
# matrix in docs/source-format.md both come from this table. Codex has no
# per-tool gate and can only turn web search off; Pi has no web tool.
TOOL_DECISIONS: dict[ToolName, dict[PermissionTool, frozenset[Decision]]] = {
    "claude": dict.fromkeys(PERMISSION_TOOLS, ANY),
    "codex": {
        **dict.fromkeys(PERMISSION_TOOLS, ALLOW),
        "websearch": frozenset(("allow", "deny")),
    },
    "opencode": dict.fromkeys(PERMISSION_TOOLS, ANY),
    "pi": {
        **dict.fromkeys(PERMISSION_TOOLS, ANY),
        "webfetch": ALLOW,
        "websearch": ALLOW,
    },
    "antigravity": dict.fromkeys(PERMISSION_TOOLS, ANY),
}


def _uncarried(target: ToolName) -> Callable[[PermissionSource], bool]:
    """Whether a permission source gives a tool a decision `target` cannot
    carry."""
    carried = TOOL_DECISIONS[target]
    return lambda permissions: any(
        decision not in carried[tool] for tool, decision in permissions.tools.items()
    )


LIMITATIONS = (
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
        _uncarried("codex"),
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
        _uncarried("pi"),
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
