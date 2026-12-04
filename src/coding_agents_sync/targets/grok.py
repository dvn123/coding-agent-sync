"""Grok Build, `~/.grok`, the CLI that replaced Cursor's.

Grok reads Claude Code's files by default: its instructions, rules, skills,
agents, MCP servers, permission rules, and hooks, shell-unwrap's included. So
the Claude target's output is Grok's too, as written, and no source is lowered
for it. It also reads Cursor's files, which the compiler no longer writes, so
that half is turned off: a file an earlier sync or Cursor itself left there
would load beside Claude's.
"""

from ..models import SyncContext
from ..output.plan import NativeValue, Plan
from .support import native_patch

# The `[compat.cursor]` cells that load a file Cursor's directory may hold.
CURSOR_CELLS = ("skills", "rules", "agents", "mcps", "hooks")


def compile_grok(ctx: SyncContext) -> Plan:
    config = ctx.home / ".grok" / "config.toml"
    patch, diagnostics = native_patch(
        config_root=ctx.config_root, target="grok", path=config, patch_name="grok"
    )
    values = tuple(
        NativeValue("grok", config, ("compat", "cursor", cell), False)
        for cell in CURSOR_CELLS
    )
    return Plan(native_values=values, native_patches=(patch,), diagnostics=diagnostics)
