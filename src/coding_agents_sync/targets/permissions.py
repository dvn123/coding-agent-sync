import functools
import hashlib
import json
import os
import shlex
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..output.plan import OwnedFile
from ..sources import (
    WINDOWS_DRIVE,
    Decision,
    PermissionSource,
    PermissionTool,
    WorkspacePermissions,
)

# Claude's file permission checks only consult Edit rules, and an Edit rule
# covers every file-editing tool, so `write` folds onto the same pattern as
# `edit`. A `Write(**)` rule parses but never matches.
CLAUDE_TOOL_PATTERNS = {
    "read": "Read(**)",
    "edit": "Edit(**)",
    "write": "Edit(**)",
    "webfetch": "WebFetch(*)",
    "websearch": "WebSearch(*)",
}
# Portable tool classes that collapse onto one gate on Claude and OpenCode, so
# they cannot carry different decisions there. Strictest first.
FOLDED_TOOLS: tuple[PermissionTool, ...] = ("edit", "write")
DECISION_STRICTNESS: tuple[Decision, ...] = ("deny", "ask", "allow")


def fold_edit_write(
    tools: Mapping[PermissionTool, Decision], target: str
) -> tuple[dict[PermissionTool, Decision], str | None]:
    """Resolve `edit` and `write` onto one decision, keeping the stricter one.

    Neither Claude nor OpenCode has a gate for writing alone: Claude's Edit
    rules cover every file-editing tool, and OpenCode's write tool asks for its
    `edit` permission. Returns the resolved map, and a note when it narrowed.
    """
    folded: dict[PermissionTool, Decision] = {
        tool: tools[tool] for tool in FOLDED_TOOLS if tool in tools
    }
    if len(set(folded.values())) <= 1:
        return dict(tools), None
    strictest = min(folded.values(), key=DECISION_STRICTNESS.index)
    spelled = ", ".join(f"{tool}: {value}" for tool, value in folded.items())
    resolved = dict(tools)
    for tool in folded:
        resolved[tool] = strictest
    return resolved, (
        f"{target} has no gate for writing alone, so {spelled} fold onto one "
        f"edit decision; applying the stricter {strictest}"
    )


def tool_patterns(
    tools: Mapping[PermissionTool, Decision],
    native: Mapping[str, str],
    decision: str,
) -> tuple[str, ...]:
    # Deduplicated, because several portable classes can share one native
    # pattern.
    return tuple(
        dict.fromkeys(
            native[tool]
            for tool, chosen in sorted(tools.items())
            if chosen == decision and tool in native
        )
    )


def external_directory_rules(
    workspace: WorkspacePermissions,
) -> list[tuple[str, list[str]]]:
    """OpenCode's own `*: ask` default sits before its built-in allows (tool
    output, tmp, config), so only a non-default decision is written over it.
    """
    return [
        *([(workspace.unmatched, ["*"])] if workspace.unmatched != "ask" else []),
        *(
            (
                decision,
                [f"{directory}/**" for directory in getattr(workspace, decision)],
            )
            for decision in ("allow", "ask", "deny")
        ),
    ]


def denied_paths(permissions: PermissionSource) -> tuple[str, ...]:
    """Secret paths plus every file below a denied workspace directory."""
    return (
        *permissions.secret_paths,
        *(f"{directory}/**" for directory in permissions.workspace.deny),
    )


def claude_path(pattern: str) -> str:
    """Claude anchors a bare pattern at the cwd and a `/` one at the settings
    file, so anywhere-patterns and absolute paths take the `//` root form.
    Windows paths match in POSIX form, `C:/x` as `/c/x`."""
    if WINDOWS_DRIVE.match(pattern):
        return f"//{pattern[0].lower()}{pattern[2:]}"
    if pattern.startswith("**/"):
        return f"//{pattern}"
    if pattern.startswith("/"):
        return f"/{pattern}"
    return pattern


def opencode_paths(pattern: str) -> tuple[str, ...]:
    """OpenCode checks a file inside the session directory by its relative
    path, which `**/x` (a regex needing a `/`) and an expanded `~/x` both miss,
    so each pattern also lands in its relative spellings."""
    if pattern.startswith("**/"):
        return (pattern, pattern.removeprefix("**/"))
    if pattern.startswith("~/"):
        relative = pattern.removeprefix("~/")
        return (pattern, f"**/{relative}", relative)
    return (pattern,)


def literal_directories(workspace: WorkspacePermissions) -> list[str]:
    return [
        directory
        for directory in workspace.allow
        if not any(character in directory for character in "*?[")
    ]


# The rules and policy shell-unwrap reads, beside its binary or, on Claude, in
# the root.
UNWRAP_RULES = Path("shell-unwrap.json")


def unwrap_rules_file(
    path: Path,
    manifest_root: Path,
    permissions: PermissionSource,
    claude_permissions: Mapping[str, Any] | None = None,
    *,
    asks: bool = True,
) -> OwnedFile:
    """The `shell-unwrap.json` at `path`: the command rules as written, which
    shell-unwrap matches against every command zsh will run; what it judges
    beyond them (the wrappers that carry an allow with their transparent
    options, the harmless assignments, the shell options a script may set, what
    to do with a command it cannot judge only because of how it is written, and
    whether a command that would prompt is denied instead); and
    `claude_permissions`, a Claude `permissions` object whose path rules judge
    redirects, for a host that has no Claude settings. Without `asks`, the deny
    rules only. Empty parts are left out."""

    def filled(part: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in part.items() if value}

    commands = permissions.commands
    rules = {
        bucket: [
            rule.model_dump(mode="json", exclude_defaults=True) for rule in bucket_rules
        ]
        for bucket, bucket_rules in commands.buckets
        if asks or bucket == "deny"
    }
    allowed = sorted({rule.command for rule in commands.allow}) if asks else []
    document = filled(
        {
            "commands": filled(
                {
                    **rules,
                    "options": filled(
                        {name: list(commands.option_tokens(name)) for name in allowed}
                    ),
                    "secret_names": list(permissions.secret_names),
                    "unmatched": asks and permissions.unmatched == "allow" and "allow",
                }
            ),
            "policy": filled(
                {
                    "wrappers": {
                        name: list(options)
                        for name, options in permissions.wrappers.items()
                    },
                    "assignments": list(permissions.assignments),
                    "shell_options": list(permissions.shell_options),
                    "restructure": permissions.restructure,
                    "prompts": permissions.prompts,
                }
            ),
            "permissions": claude_permissions,
        }
    )
    text = json.dumps(document, indent=2, sort_keys=True) + "\n"
    return OwnedFile(path, text.encode(), manifest_root)


# shell-unwrap's hook: one Go binary, the Antigravity, Claude, and Codex hooks
# by host argument, which Pi's extension and OpenCode's plugin ask to judge
# every command. It is built from a checkout of shell-unwrap,
# beside this repository's checkout unless SHELL_UNWRAP_SOURCE names another,
# once per source and Go version, and cached.
UNWRAP_SOURCE = Path(
    os.environ.get("SHELL_UNWRAP_SOURCE") or Path(__file__).parents[4] / "shell-unwrap"
)
UNWRAP_NAME = "shell-unwrap.exe" if os.name == "nt" else "shell-unwrap"
UNWRAP_HOOK_PATH = Path("hooks") / UNWRAP_NAME
UNWRAP_TIMEOUT_SECONDS = 10


# Claude Code and Codex send hook input as compact JSON, and a quote inside a
# string value is escaped, so only the field itself matches.
UNWRAP_BYPASS = '"permission_mode":"bypassPermissions"'
# What the binary is built from; go.sum pins the modules Go fetches for it.
UNWRAP_BUILD_INPUTS = ("go.mod", "go.sum", "cmd", "internal")


class UnwrapBuildError(RuntimeError):
    """The shell-unwrap binary could not be built."""


def _go(*args: str) -> subprocess.CompletedProcess[str]:
    if not UNWRAP_SOURCE.is_dir():
        raise UnwrapBuildError(
            f"no shell-unwrap checkout at {UNWRAP_SOURCE}; clone it there or "
            "set SHELL_UNWRAP_SOURCE"
        )
    env = {**os.environ, "CGO_ENABLED": "0", "GOFLAGS": "-mod=readonly"}
    try:
        return subprocess.run(
            ["go", *args],
            cwd=UNWRAP_SOURCE,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        raise UnwrapBuildError(
            "shell-unwrap's hook builds with Go 1.26 or later; `go` is not on PATH"
        ) from None
    except subprocess.CalledProcessError as error:
        raise UnwrapBuildError(
            f"`go {' '.join(args)}` failed in {UNWRAP_SOURCE}:\n{error.stderr}"
        ) from None


@functools.cache
def unwrap_binary_path() -> Path:
    """The shell-unwrap binary for this machine, built from the checkout once
    per source and Go version."""
    digest = hashlib.sha256(_go("env", "GOVERSION").stdout.encode())
    inputs = (UNWRAP_SOURCE / name for name in UNWRAP_BUILD_INPUTS)
    for path in sorted(p for root in inputs for p in (root, *root.rglob("*"))):
        if path.is_file():
            relative = path.relative_to(UNWRAP_SOURCE).as_posix()
            digest.update(relative.encode() + b"\0" + path.read_bytes())
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    binary = (
        cache
        / "coding-agents-sync/shell-unwrap"
        / digest.hexdigest()[:16]
        / UNWRAP_NAME
    )
    if not binary.is_file():
        binary.parent.mkdir(parents=True, exist_ok=True)
        building = binary.with_name(f".{UNWRAP_NAME}.{os.getpid()}")
        flags = "-s -w -buildid="
        _go(
            "build",
            "-trimpath",
            f"-ldflags={flags}",
            "-o",
            str(building),
            "./cmd/shell-unwrap",
        )
        building.replace(binary)
    return binary


def unwrap_binary(script: Path, manifest_root: Path) -> OwnedFile:
    """The shell-unwrap binary, installed at `script`."""
    return OwnedFile(
        script,
        unwrap_binary_path().read_bytes(),
        manifest_root,
        structured=False,
        executable=True,
    )


def unwrap_command(
    binary: str,
    host: str,
    fallback: Mapping[str, Any],
    *,
    silent_in_bypass: bool = False,
) -> str:
    """The shell command that runs the hook binary at `binary`, a shell word.

    When it cannot run, the command prints `fallback`, or, with
    `silent_in_bypass`, nothing for an event in bypass permissions mode.
    """
    run = f"{binary} {host} 2>/dev/null"
    printed = f"printf %s {shlex.quote(json.dumps(fallback))}"
    if not silent_in_bypass:
        return f"{run} || {printed}"
    bypass = shlex.quote(UNWRAP_BYPASS)
    return (
        f'input=$(cat); printf %s "$input" | {run}'
        f" || case $input in *{bypass}*) ;; *) {printed} ;; esac"
    )


def unwrap_unavailable(decision: str) -> dict[str, Any]:
    """What a PreToolUse hook prints when shell-unwrap cannot run."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": (
                "shell-unwrap could not run, so its guards were not checked"
            ),
        }
    }


def pre_tool_hook(matcher: str, command: str) -> dict[str, Any]:
    """A PreToolUse command hook in the shape Claude, Codex, and Antigravity
    share."""
    return {
        "matcher": matcher,
        "hooks": [
            {"type": "command", "command": command, "timeout": UNWRAP_TIMEOUT_SECONDS}
        ],
    }
