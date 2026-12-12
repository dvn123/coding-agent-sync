import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from unittest import mock

import yaml
from pydantic import ValidationError

from coding_agents_sync import run_sync
from coding_agents_sync.io import (
    MANAGED_MANIFEST,
    ManagedEntryConflict,
    safe_load_yaml,
    sync_manifested_entries,
)
from coding_agents_sync.ir import applies_to
from coding_agents_sync.limits import required_omissions
from coding_agents_sync.output.native import NativeConfigError
from coding_agents_sync.output.patches import PatchError
from coding_agents_sync.sources import (
    AgentSource,
    CommandPermissions,
    CommandSource,
    PermissionPolicyDocument,
    PermissionSource,
    SourceSchemaError,
    describe_rule,
    load_permissions,
)
from coding_agents_sync.targets.opencode import UNWRAP_PLUGIN
from coding_agents_sync.targets.permissions import (
    UNWRAP_NAME,
    unwrap_binary_path,
    unwrap_command,
)
from coding_agents_sync.targets.pi import UNWRAP_EXTENSION


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        write(root / relative, content)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def claude_settings(home: Path) -> Any:
    return load_json(home / ".claude/settings.json")


def opencode_config(home: Path) -> Any:
    return load_json(home / ".config/opencode/opencode.json")


def frontmatter(path: Path) -> Any:
    return safe_load_yaml(path.read_text(encoding="utf-8").split("---")[1])


def existing(home: Path, paths: Iterable[str]) -> list[str]:
    return [path for path in paths if (home / path).exists()]


TARGET_NAMES = ("claude", "codex", "opencode", "pi", "antigravity")


def owed_omits(source: Any, blocks: dict[str, dict[str, Any]]) -> None:
    """Acknowledge in `blocks` every loss `limits` says `source` owes."""
    for target in TARGET_NAMES:
        if applies_to(source, target) and (owed := required_omissions(source, target)):
            blocks.setdefault(target, {})["omit"] = sorted(owed)


def source_doc(
    kind: str,
    body: str,
    *,
    description: str = "",
    extra: dict[str, Any] | None = None,
) -> str:
    meta: dict[str, Any] = {"description": description}
    target_blocks: dict[str, dict[str, Any]] = {}
    if extra:
        for key, value in extra.items():
            if ":" in key and (target := key.partition(":")[0]) in TARGET_NAMES:
                target_blocks.setdefault(target, {}).setdefault("native", {})[
                    key.partition(":")[2]
                ] = value
            elif key in TARGET_NAMES and isinstance(value, dict):
                target_blocks.setdefault(key, {}).setdefault("native", {}).update(value)
            else:
                meta[key] = value
    if model := {"agent": AgentSource, "command": CommandSource}.get(kind):
        with contextlib.suppress(ValidationError):
            owed_omits(
                model.model_validate({**meta, "path": Path("source.md"), "body": ""}),
                target_blocks,
            )
    if target_blocks:
        meta["targets"] = target_blocks
    yaml_text = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{yaml_text}\n---\n{body}"


def source_file(
    path: str, kind: str, extra: dict[str, Any] | None = None
) -> dict[str, str]:
    return {path: source_doc(kind, "body\n", description="Test source", extra=extra)}


def agent_file(extra: dict[str, Any]) -> dict[str, str]:
    return source_file("agents/reviewer.md", "agent", extra)


def claude_agent(**native: Any) -> dict[str, str]:
    return agent_file({"claude": native})


def opencode_agent(**native: Any) -> dict[str, str]:
    return agent_file({"opencode": native})


type Rules = list[list[str] | dict[str, Any]]


def permission_policy_doc(
    *,
    secret_paths: list[str] | None = None,
    secret_names: list[str] | None = None,
    wrappers: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    source: dict[str, Any] = {
        "description": "permissions",
        "wrappers": {name: [] for name in wrappers or []},
        "secret_paths": secret_paths or [],
        "secret_names": secret_names or [],
        **(extra or {}),
    }
    with contextlib.suppress(ValidationError):
        policy = PermissionPolicyDocument.model_validate(source)
        targets: dict[str, dict[str, Any]] = {}
        owed_omits(
            PermissionSource(
                paths=(),
                commands=CommandPermissions(),
                **policy.model_dump(exclude={"targets"}),
            ),
            targets,
        )
        if targets:
            source["targets"] = targets
    return yaml.safe_dump(source, sort_keys=False)


def permission_rules_doc(
    *,
    allow: Rules | None = None,
    ask: Rules | None = None,
    deny: Rules | None = None,
    options: dict[str, list[str]] | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    source: dict[str, Any] = {
        "options": options or {},
        "allow": allow or [],
        "ask": ask or [],
        "deny": deny or [],
    }
    if extra:
        source.update(extra)
    return yaml.safe_dump(source, sort_keys=False)


def permission_files(
    *,
    allow: Rules | None = None,
    ask: Rules | None = None,
    deny: Rules | None = None,
    options: dict[str, list[str]] | None = None,
    wrappers: list[str] | None = None,
    secret_paths: list[str] | None = None,
    secret_names: list[str] | None = None,
    tools: dict[str, str] | None = None,
    workspace: dict[str, Any] | None = None,
    unmatched: str | None = None,
    restructure: str | None = None,
    prompts: str | None = None,
    targets: dict[str, Any] | None = None,
) -> dict[str, str]:
    policy_extra: dict[str, Any] = {}
    if restructure is not None:
        policy_extra["restructure"] = restructure
    if prompts is not None:
        policy_extra["prompts"] = prompts
    if targets is not None:
        policy_extra["targets"] = targets
    if tools is not None:
        policy_extra["tools"] = tools
    if workspace is not None:
        policy_extra["workspace"] = workspace
    if unmatched is not None:
        policy_extra["unmatched"] = unmatched
    return {
        "permissions/policy.yaml": permission_policy_doc(
            secret_paths=secret_paths,
            secret_names=secret_names,
            wrappers=wrappers,
            extra=policy_extra or None,
        ),
        "permissions/commands/test.yaml": permission_rules_doc(
            allow=allow,
            ask=ask,
            deny=deny,
            options=options,
        ),
    }


def write_permissions(config_root: Path, **rules: Any) -> None:
    write_files(config_root, permission_files(**rules))


def model_policy_doc(
    *, default: str = "sweet-spot", sweet_model: str = "claude-sonnet-5"
) -> str:
    return yaml.safe_dump(
        {
            "default": default,
            "profiles": {
                "sweet-spot": {
                    "claude": {"model": sweet_model, "effort": "xhigh"},
                    "opencode": {
                        "model": "amazon-bedrock/global.openai.gpt-5.6-luna",
                        "effort": "xhigh",
                    },
                    "pi": {"model": "anthropic/claude-sonnet-5", "effort": "xhigh"},
                },
                "inherit": {},
            },
        },
        sort_keys=False,
    )


def opencode_rules(config: dict[str, Any], action: str) -> dict[str, str]:
    """One action's native rules as an ordered resource map.

    Re-inserting a repeated resource keeps it at its last position, so the map
    resolves exactly as OpenCode's last-match evaluation of the list does.
    """
    rules: dict[str, str] = {}
    for rule in config["permissions"]:
        if rule["action"] == action:
            rules.pop(rule["resource"], None)
            rules[rule["resource"]] = rule["effect"]
    return rules


def shell_unwrap_judgments(home: Path, commands: Iterable[str]) -> dict[str, Any]:
    """Each command's verdict from the `judge` host of the installed OpenCode binary."""
    binary = home / ".config/opencode" / UNWRAP_NAME
    return {
        command: json.loads(
            subprocess.run(
                [str(binary), "judge"],
                input=json.dumps({"commands": [command], "cwd": str(home)}),
                # The home the rules were compiled for.
                env={**os.environ, "HOME": str(home)},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        for command in commands
    }


def opencode_file_judgments(home: Path, files: dict[str, bool]) -> dict[str, str]:
    """The installed OpenCode binary's decision for a tool that reads each
    path, or writes it where its value is true, in a session at
    `<home>/project`. A `~/` path is the home the rules were compiled for."""
    binary = home / ".config/opencode" / UNWRAP_NAME
    request = {"cwd": str(home / "project")}
    return {
        path: json.loads(
            subprocess.run(
                [str(binary), "judge"],
                input=json.dumps(
                    {**request, "files": [{"path": path, "write": write}]}
                ),
                env={**os.environ, "HOME": str(home)},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )["decision"]
        for path, write in files.items()
    }


def codex_ask_warning(rules: str) -> str:
    return (
        "Warning: Codex prefix rules cannot hold a text predicate or an exact "
        "match, and its hooks cannot ask, so these asks fall to its approval "
        f"flow: {rules}: <config>/permissions/policy.yaml"
    )


def runner_skill(config_root: Path) -> None:
    write(
        config_root / "skills" / "runner" / "SKILL.md",
        source_doc("skill", "Skill body\n", description="runner"),
    )
    script = config_root / "skills" / "runner" / "scripts" / "poll.sh"
    write(script, "#!/usr/bin/env bash\necho hi\n")
    script.chmod(0o755)
    write(config_root / "skills" / "runner" / "references" / "notes.md", "notes\n")


class SyncCase(unittest.TestCase):
    def new_roots(self) -> tuple[Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        return root / "coding-agents", root / "home"


class RejectedSourceTests(SyncCase):
    def test_invalid_agent_sources_are_rejected(self) -> None:
        def owned(field: str, value: str) -> dict[str, str]:
            files = agent_file({"model_policy": "sweet-spot", field: value})
            return {"model-policy.yaml": model_policy_doc(), **files}

        rows = {
            SourceSchemaError: (
                (
                    "unknown model profile",
                    {
                        "model-policy.yaml": model_policy_doc(),
                        **agent_file({"model_policy": "missing"}),
                    },
                    "unknown model policy",
                ),
                (
                    "portable tool allowlist",
                    agent_file({"tools": {"allow": ["Read", "Grep"]}}),
                    "tools",
                ),
                (
                    "portable tools beside a native field",
                    agent_file(
                        {"tools": {"inherit": True}, "opencode:mode": "subagent"}
                    ),
                    "tools",
                ),
                (
                    "portable tools inherit false",
                    agent_file({"tools": {"inherit": False}}),
                    "tools",
                ),
            ),
            ValueError: (
                ("claude model", owned("claude:model", "opus"), "owns Claude fields"),
                (
                    "opencode model",
                    owned("opencode:model", "x/y"),
                    "owns OpenCode fields",
                ),
                (
                    "claude permissionMode",
                    claude_agent(permissionMode="readOnly"),
                    "permissionMode\n  Input should be 'default'",
                ),
                (
                    "claude memory",
                    claude_agent(memory="session"),
                    "memory\n  Input should be 'user'",
                ),
                (
                    "claude isolation",
                    claude_agent(isolation="sandbox"),
                    "isolation\n  Input should be 'worktree'",
                ),
                (
                    "claude effort",
                    claude_agent(effort="highest"),
                    "effort\n  Input should be 'low'",
                ),
                (
                    "opencode mode",
                    opencode_agent(mode="sub-agent"),
                    "mode\n  Input should be 'subagent'",
                ),
                (
                    "opencode permission effect",
                    opencode_agent(permissions=[{"action": "edit", "effect": "no"}]),
                    "permissions.0.effect",
                ),
                (
                    # The v1 map would send the file through OpenCode's migration.
                    "opencode v1 permission map",
                    opencode_agent(permission={"edit": "deny"}),
                    "permission\n",
                ),
                (
                    "claude tools inherit",
                    claude_agent(tools="inherit", disallowedTools=["Edit", "Write"]),
                    "does not accept `inherit`",
                ),
                *(
                    (
                        f"claude tool entry {entry}",
                        claude_agent(tools=[entry]),
                        "is not a tool name",
                    )
                    for entry in ("read", "web_fetch", "mcp__*")
                ),
                (
                    "claude tools all disallowed",
                    claude_agent(tools=["Read", "Edit"], disallowedTools="Read, Edit"),
                    "zero tools",
                ),
                (
                    # Valid for Claude, but OpenCode takes #RRGGBB or a theme name.
                    "color outside OpenCode's palette",
                    agent_file({"color": "chartreuse"}),
                    "is not an OpenCode color",
                ),
            ),
        }
        for error, cases in rows.items():
            for name, files, pattern in cases:
                with self.subTest(name):
                    config_root, home = self.new_roots()
                    write_files(config_root, files)

                    with self.assertRaisesRegex(error, pattern):
                        run_sync(config_root=config_root, home=home)

    def test_invalid_permission_sources_are_rejected(self) -> None:
        git_status = permission_files(allow=[["git", "status"]])
        rows = {
            SourceSchemaError: (
                (
                    "repeated secret path",
                    permission_files(secret_paths=["**/.env", "**/.env"]),
                    "entries must be unique",
                ),
                (
                    "secret path with spaces",
                    permission_files(secret_paths=["path with spaces"]),
                    "secret_paths.0",
                ),
                (
                    # Claude reads `/x` as settings-relative and bare paths as
                    # cwd-relative, so neither means one thing on every target.
                    "absolute secret path",
                    permission_files(secret_paths=["/etc/secret"]),
                    "secret_paths.0",
                ),
                (
                    "bare secret path",
                    permission_files(secret_paths=[".env"]),
                    "secret_paths.0",
                ),
                *(
                    (
                        # One space may anchor a token boundary; anything else
                        # at the edge (a YAML block scalar's newline, a double
                        # space) never matches.
                        f"text predicate {text!r}",
                        permission_files(deny=[{"prefix": ["curl"], "text": [text]}]),
                        r"deny\.0\.text\.0",
                    )
                    for text in (" -T\n", "  -T", " ", "")
                ),
                (
                    "the same rule in two fragments",
                    {
                        **git_status,
                        "permissions/commands/other.yaml": permission_rules_doc(
                            allow=[["git", "status"]]
                        ),
                    },
                    "duplicate permission rule",
                ),
                (
                    "a broad allow containing a narrower allow",
                    permission_files(allow=[["git"], ["npm"], ["git", "status"]]),
                    "permission rules overlap: allow git contains allow git status",
                ),
                (
                    "an ask containing a narrower allow",
                    {
                        **permission_files(allow=[["git", "log", "-p"]]),
                        "permissions/commands/other.yaml": permission_rules_doc(
                            ask=[["git", "log"]]
                        ),
                    },
                    "permission rules overlap: ask git log contains allow git log -p",
                ),
                (
                    "local fragment repeating a committed rule",
                    {
                        **git_status,
                        "permissions.local/dup.yaml": "ask:\n- [git, status]\n",
                    },
                    "duplicate permission rule",
                ),
                (
                    # A command's option vocabulary has one home, so a second
                    # declaration is an error rather than a silent union.
                    "option vocabulary declared twice",
                    {
                        **permission_files(options={"git": ["-C"]}),
                        "permissions/commands/other.yaml": permission_rules_doc(
                            options={"git": ["-c"]}
                        ),
                    },
                    "a command's option vocabulary has one home",
                ),
                (
                    "retired defaults block",
                    {
                        "permissions/policy.yaml": permission_policy_doc(
                            extra={"defaults": {"unmatched": "ask"}}
                        ),
                    },
                    "Extra inputs are not permitted",
                ),
                (
                    "reason on an allow",
                    permission_files(allow=[{"prefix": ["fd"], "reason": "no"}]),
                    "only a deny",
                ),
                (
                    "rule with both prefix and exact",
                    {
                        "permissions/policy.yaml": "",
                        "permissions/commands/rules.yaml": (
                            "allow:\n- {prefix: git, exact: git status}\n"
                        ),
                    },
                    "one of prefix or exact",
                ),
            ),
            ValueError: (
                (
                    "unmatched allow without its omissions",
                    {"permissions/policy.yaml": "unmatched: allow\n"},
                    "unmatched is unsupported on (claude|codex)",
                ),
            ),
        }
        for error, cases in rows.items():
            for name, files, pattern in cases:
                with self.subTest(name):
                    config_root, home = self.new_roots()
                    write_files(config_root, files)

                    with self.assertRaisesRegex(error, pattern):
                        run_sync(config_root=config_root, home=home)

    def test_invalid_rule_skill_command_and_mcp_sources_are_rejected(self) -> None:
        skill = source_file("skills/one/SKILL.md", "skill")
        rows = {
            SourceSchemaError: (
                (
                    "reserved generated rule filename",
                    source_file("rules/coding-agents-global.md", "rule"),
                    "reserved rule filename",
                ),
                (
                    "duplicate native key",
                    {
                        "rules/duplicate.md": "---\ntargets:\n  claude:\n    native:\n"
                        "      model: first\n      model: second\n---\nRule body\n"
                    },
                    "duplicate YAML key `model`",
                ),
                (
                    "mcp server with two transports",
                    {"mcp/both.yaml": "command: x\nurl: https://example.com/mcp\n"},
                    "exactly one of command",
                ),
            ),
            ValueError: (
                (
                    "only naming an unknown target",
                    source_file("rules/s.md", "rule", {"only": ["cursor", "nope"]}),
                    "Input should be .claude.",
                ),
                (
                    "native block for a target outside only",
                    source_file(
                        "rules/s.md", "rule", {"only": ["codex"], "claude": {"x": 1}}
                    ),
                    "targets outside only",
                ),
                (
                    "outdated frontmatter in two sources",
                    {
                        "rules/old.md": "---\nkind: rule\n---\nbody\n",
                        "skills/old/SKILL.md": "---\nname: renamed\n---\nbody\n",
                    },
                    r"(?s)invalid coding-agent source.*rules/old\.md"
                    r".*skills/old/SKILL\.md",
                ),
                (
                    "codex rule with unknown fields",
                    source_file(
                        "rules/git.md",
                        "rule",
                        {
                            "codex:rules": [
                                {
                                    "pattern": ["git", "push"],
                                    "decision": "forbidden",
                                    "match": ["git push --force"],
                                }
                            ]
                        },
                    ),
                    "invalid codex native fields",
                ),
                (
                    "codex rule with an empty pattern",
                    source_file(
                        "rules/e.md",
                        "rule",
                        {"codex:rules": [{"pattern": [], "decision": "prompt"}]},
                    ),
                    "at least 1 item",
                ),
                (
                    "codex rule with an unknown decision",
                    source_file(
                        "rules/m.md",
                        "rule",
                        {"codex:rules": [{"pattern": ["x"], "decision": "maybe"}]},
                    ),
                    "Input should be 'allow', 'prompt' or 'forbidden'",
                ),
                (
                    "codex skill with unknown frontmatter",
                    source_file(
                        "skills/s1/SKILL.md", "skill", {"codex:unknown-native": "kept"}
                    ),
                    "invalid codex native fields",
                ),
                (
                    "unknown opencode command field",
                    source_file(
                        "commands/one.md", "command", {"opencode:unknown": "x"}
                    ),
                    "invalid opencode native fields",
                ),
                *(
                    (
                        # Claude and Codex serve commands as skills, so both
                        # would answer one /one.
                        f"command named like a skill on {target}",
                        {
                            **skill,
                            **source_file(
                                "commands/one.md", "command", {"only": [target]}
                            ),
                        },
                        "collides with the skill",
                    )
                    for target in ("claude", "codex")
                ),
                (
                    "claude-mcp patch overwriting a disabled server's command",
                    {
                        "mcp/browser.yaml": "only: [claude]\ncommand: browser-mcp\n"
                        "enabled: false\n",
                        "patches/claude-mcp.yaml": "set:\n"
                        "  /mcpServers/browser/command: other-mcp\n",
                    },
                    "Overlapping native pointers: /mcpServers/browser/command",
                ),
                *(
                    (
                        f"{patch} patch overwriting a generated mcp command",
                        {
                            "mcp/browser.yaml": "command: browser-mcp\n",
                            f"patches/{patch}.yaml": f"set:\n  {pointer}: other-mcp\n",
                        },
                        "Overlapping native pointers",
                    )
                    for patch, pointer in (
                        ("claude-mcp", "/mcpServers/browser/command"),
                        ("codex", "/mcp_servers/browser/command"),
                    )
                ),
            ),
        }
        for error, cases in rows.items():
            for name, files, pattern in cases:
                with self.subTest(name):
                    config_root, home = self.new_roots()
                    write_files(config_root, files)

                    with self.assertRaisesRegex(error, pattern):
                        run_sync(config_root=config_root, home=home)

    def test_disabling_a_server_moves_its_claude_entry_to_an_opt_in_file(self) -> None:
        """Claude has no user-level off switch, so a disabled server leaves
        `.claude.json` for a `--mcp-config` file, taking its patched fields."""
        config_root, home = self.new_roots()
        server = "only: [claude]\nurl: https://example.test/mcp\n"
        write_files(
            config_root,
            {
                "mcp/remote.yaml": server,
                "patches/claude-mcp.yaml": "set:\n"
                "  /mcpServers/remote/headers/X-Key: ${KEY}\n",
            },
        )
        opt_in = home / ".claude/mcp/remote.json"

        def registered() -> dict[str, Any]:
            return json.loads((home / ".claude.json").read_text()).get("mcpServers", {})

        run_sync(config_root=config_root, home=home)
        self.assertEqual(
            registered()["remote"],
            {
                "type": "http",
                "url": "https://example.test/mcp",
                "headers": {"X-Key": "${KEY}"},
            },
        )
        self.assertFalse(opt_in.exists())

        write(config_root / "mcp/remote.yaml", server + "enabled: false\n")
        run_sync(config_root=config_root, home=home)
        self.assertNotIn("remote", registered())
        self.assertEqual(
            json.loads(opt_in.read_text()),
            {
                "mcpServers": {
                    "remote": {
                        "type": "http",
                        "url": "https://example.test/mcp",
                        "headers": {"X-Key": "${KEY}"},
                    }
                }
            },
        )

        write(config_root / "mcp/remote.yaml", server)
        run_sync(config_root=config_root, home=home)
        self.assertIn("remote", registered())
        self.assertFalse(opt_in.exists())

    def test_patch_cannot_contribute_command_permissions(self) -> None:
        """Command decisions have one writer, so the patch route is closed."""
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["kubectl", "get"]])
        for patch, error in (
            (
                "extend:\n"
                "  /permissions:\n"
                "  - {action: shell, resource: 'kubectl *', effect: deny}\n",
                "never with shell rules",
            ),
            # A wildcard action matches `shell` too, and would land last.
            (
                "extend:\n"
                "  /permissions:\n"
                "  - {action: '*', resource: '*', effect: allow}\n",
                "never with shell rules",
            ),
            (
                "overlay:\n  /permission/bash:\n    'kubectl get secret*': ask\n",
                "cannot touch /permission/bash",
            ),
        ):
            with self.subTest(patch=patch):
                write(
                    config_root / "patches/opencode.yaml",
                    f"{patch}",
                )
                with self.assertRaisesRegex(PatchError, error):
                    run_sync(config_root=config_root, home=home)
                self.assertFalse((home / ".config/opencode/opencode.json").exists())

    def test_an_unusable_native_file_is_refused_and_left_untouched(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        config = home / ".config/opencode/opencode.json"
        write(config, "{ broken json")

        with self.assertRaisesRegex(NativeConfigError, "invalid native config"):
            run_sync(config_root=config_root, home=home)

        self.assertEqual(config.read_text(), "{ broken json")

    def test_raw_manifest_input_fails_before_portable_or_native_writes(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "global" / "AGENTS.md",
            source_doc("global", "Global body\n"),
        )
        write_permissions(config_root, tools={"read": "allow"})
        write(
            config_root
            / "target-config"
            / "claude"
            / "raw"
            / "nested"
            / MANAGED_MANIFEST,
            "forbidden\n",
        )

        with self.assertRaisesRegex(ValueError, "may not be a managed manifest"):
            run_sync(config_root=config_root, home=home)

        self.assertFalse((home / ".claude/CLAUDE.md").exists())
        self.assertFalse((home / ".claude/settings.json").exists())
        self.assertFalse((config_root / ".coding-agents-native.json").exists())

    def test_a_generated_path_holding_unmanifested_content_is_refused(self) -> None:
        config_root, home = self.new_roots()
        write_files(config_root, source_file("global/AGENTS.md", "global"))
        notes = home / ".claude/CLAUDE.md"
        write(notes, "My own notes\n")

        with self.assertRaisesRegex(
            ManagedEntryConflict, "Refusing to claim unmanifested generated file"
        ):
            run_sync(config_root=config_root, home=home)

        self.assertEqual(notes.read_text(), "My own notes\n")

    def test_a_modified_generated_file_is_not_replaced(self) -> None:
        config_root, home = self.new_roots()
        write_files(config_root, source_file("rules/python.md", "rule"))
        run_sync(config_root=config_root, home=home)
        rule = home / ".claude/rules/python.md"
        write(rule, "Modified generated body\n")

        with self.assertRaisesRegex(
            ManagedEntryConflict, "Refusing to replace modified generated file"
        ):
            run_sync(config_root=config_root, home=home)

    def test_a_modified_generated_entry_is_not_pruned(self) -> None:
        rows = (
            (
                "file",
                source_file("rules/python.md", "rule"),
                ".claude/rules/python.md",
                "rules",
                "Refusing to replace modified generated file",
            ),
            (
                "tree",
                source_file("skills/tool/SKILL.md", "skill"),
                ".claude/skills/tool/SKILL.md",
                "skills",
                "Refusing to replace modified generated dir",
            ),
        )
        for name, files, generated, source_dir, message in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_files(config_root, files)
                run_sync(config_root=config_root, home=home)
                write(home / generated, "modified\n")
                shutil.rmtree(config_root / source_dir)

                with self.assertRaisesRegex(ManagedEntryConflict, message):
                    run_sync(config_root=config_root, home=home)

    def test_a_pruned_nested_entry_takes_the_directories_it_emptied(self) -> None:
        _, root = self.new_roots()
        write(root / "plugins/guard/hooks/index.js", "generated\n")
        write(root / "plugins/kept.js", "user\n")
        sync_manifested_entries(root, {"plugins/guard/hooks/index.js"}, "file")

        sync_manifested_entries(root, set(), "file")

        self.assertFalse((root / "plugins/guard").exists())
        self.assertTrue((root / "plugins/kept.js").exists())


class ModelPolicyTests(SyncCase):
    def test_agent_deny_lowers_to_each_targets_tool_gates(self) -> None:
        """Claude and OpenCode take every entry; Codex takes `shell` as a
        disabled tool, owing omits for the rest."""
        config_root, home = self.new_roots()
        write(
            config_root / "agents" / "reviewer.md",
            source_doc(
                "agent",
                "Review body\n",
                extra={
                    "deny": ["shell", "edit", "delegate"],
                    "claude:disallowedTools": ["WebFetch", "Bash"],
                    "opencode:permissions": [{"action": "webfetch", "effect": "deny"}],
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            frontmatter(home / ".claude/agents/reviewer.md")["disallowedTools"],
            ["Bash", "Edit", "Write", "NotebookEdit", "Agent", "WebFetch"],
        )
        self.assertEqual(
            frontmatter(home / ".config/opencode/agents/reviewer.md")["permissions"],
            [
                {"action": action, "resource": "*", "effect": "deny"}
                for action in ("shell", "edit", "subagent", "webfetch")
            ],
        )
        codex = tomllib.loads((home / ".codex/agents/reviewer.toml").read_text())
        self.assertEqual(codex["features"], {"shell_tool": False})
        # The subagents package strips its own tool from every child, so
        # `delegate` needs no entry.
        pi = frontmatter(home / ".pi/agent/agents/reviewer.md")
        self.assertEqual(
            pi["permission"], {"bash": "deny", "edit": "deny", "write": "deny"}
        )
        self.assertIn("mcp__*", pi["tools"])
        self.assertEqual(
            frontmatter(home / ".gemini/config/agents/reviewer.md")["tools"],
            ["read_file", "search_web"],
        )

    def test_model_policy_lowers_named_agents_without_touching_codex(self) -> None:
        """Native tool policy beside a model policy stays as written."""
        config_root, home = self.new_roots()
        write(config_root / "model-policy.yaml", model_policy_doc())
        write(
            config_root / "agents" / "cheap.md",
            source_doc(
                "agent",
                "Cheap body\n",
                extra={
                    "claude": {"disallowedTools": ["Edit", "Write", "Agent"]},
                    "opencode": {
                        "mode": "subagent",
                        "permissions": [
                            {"action": "edit", "effect": "deny"},
                            {"action": "subagent", "effect": "deny"},
                        ],
                    },
                    "codex:model": "gpt-5",
                    "codex:model_reasoning_effort": "high",
                },
            ),
        )
        write(
            config_root / "agents" / "open.md",
            source_doc(
                "agent",
                "Open body\n",
                extra={"model_policy": "inherit", "opencode:mode": "subagent"},
            ),
        )

        run_sync(config_root=config_root, home=home)

        claude_cheap = frontmatter(home / ".claude/agents/cheap.md")
        claude_open = frontmatter(home / ".claude/agents/open.md")
        opencode_cheap = frontmatter(home / ".config/opencode/agents/cheap.md")
        opencode_open = frontmatter(home / ".config/opencode/agents/open.md")
        codex_cheap = tomllib.loads((home / ".codex/agents/cheap.toml").read_text())
        self.assertEqual(
            (claude_cheap["model"], claude_cheap["effort"]),
            ("claude-sonnet-5", "xhigh"),
        )
        self.assertEqual(claude_cheap["disallowedTools"], ["Edit", "Write", "Agent"])
        self.assertEqual(claude_open["model"], "inherit")
        self.assertNotIn("effort", claude_open)
        self.assertEqual(
            opencode_cheap["model"], "amazon-bedrock/global.openai.gpt-5.6-luna"
        )
        self.assertEqual(
            opencode_cheap["request"], {"body": {"reasoningEffort": "xhigh"}}
        )
        self.assertEqual(
            [rule["action"] for rule in opencode_cheap["permissions"]],
            ["edit", "subagent"],
        )
        self.assertNotIn("model", opencode_open)
        self.assertNotIn("request", opencode_open)
        self.assertEqual(
            (codex_cheap["model"], codex_cheap["model_reasoning_effort"]),
            ("gpt-5", "high"),
        )
        pi_cheap = frontmatter(home / ".pi/agent/agents/cheap.md")
        pi_open = frontmatter(home / ".pi/agent/agents/open.md")
        self.assertEqual(
            (pi_cheap["model"], pi_cheap["thinking"]),
            ("anthropic/claude-sonnet-5", "xhigh"),
        )
        self.assertFalse({"model", "thinking"} & set(pi_open))

    def test_antigravity_lowers_commands_and_mcp(self) -> None:
        """A command becomes a slash-only skill, and the empty `mcp_config.json`
        Antigravity creates takes servers."""
        config_root, home = self.new_roots()
        write_files(
            config_root,
            {
                **source_file("commands/ship.md", "command"),
                "mcp/local.yaml": "only: [antigravity]\ncommand: local-mcp\n"
                "tools:\n  erase: deny\n",
            },
        )
        write(home / ".gemini/config/mcp_config.json", "")

        run_sync(config_root=config_root, home=home)

        root = home / ".gemini/config"
        self.assertEqual(
            frontmatter(root / "skills/ship/SKILL.md"),
            {
                "name": "ship",
                "description": "Test source",
                "disable-model-invocation": True,
            },
        )
        self.assertEqual(
            load_json(root / "mcp_config.json"),
            {
                "mcpServers": {
                    "local": {"command": "local-mcp", "disabledTools": ["erase"]}
                }
            },
        )

    def test_antigravity_hook_decides_file_tools_by_the_path_rules(self) -> None:
        """Antigravity's own file rules hold no glob, so the hook judges each
        file tool's call; a deny whose path is exact or a directory also lands
        as a native rule, for a tool the hook does not know."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            secret_paths=["**/.env", "~/.aws/credentials"],
            workspace={"allow": ["~/shared"], "edit_ask": ["~/shared/locked"]},
        )

        run_sync(config_root=config_root, home=home)

        settings = load_json(home / ".gemini/antigravity-cli/settings.json")
        self.assertEqual(
            settings["permissions"],
            {
                "allow": ["read_url(*)"],
                "deny": [f"read_file({home.as_posix()}/.aws/credentials)"],
            },
        )
        hooks = load_json(home / ".gemini/config/hooks.json")
        (hook,) = hooks["coding-agents"]["PreToolUse"]
        work = home / "work"
        work.mkdir()

        def decision(name: str, argument: str, path: str) -> str:
            self.assertRegex(name, f"^({hook['matcher']})$")
            event = {
                "toolCall": {"name": name, "args": {argument: path}},
                "cwd": str(work),
            }
            output = subprocess.run(
                hook["hooks"][0]["command"],
                shell=True,
                input=json.dumps(event),
                env={**os.environ, "HOME": str(home)},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            return json.loads(output)["decision"]

        shared = home.as_posix() + "/shared"
        self.assertEqual(
            {
                "read in the workspace": decision("read_file", "Path", "a.txt"),
                "edit in the workspace": decision(
                    "write_to_file", "TargetFile", "a.txt"
                ),
                "read a glob secret": decision("read_file", "Path", "x/.env"),
                "search a glob secret": decision("grep_search", "SearchPath", ".env"),
                "edit an allowed directory": decision(
                    "replace_file_content", "TargetFile", f"{shared}/a.txt"
                ),
                "edit an edit-ask directory": decision(
                    "write_to_file", "TargetFile", f"{shared}/locked/a.txt"
                ),
                "read an edit-ask directory": decision(
                    "list_dir", "DirectoryPath", f"{shared}/locked"
                ),
                "read elsewhere": decision("view_file", "AbsolutePath", "/etc/hosts"),
            },
            {
                "read in the workspace": "auto_approve",
                "edit in the workspace": "auto_approve",
                "read a glob secret": "deny",
                "search a glob secret": "deny",
                "edit an allowed directory": "auto_approve",
                "edit an edit-ask directory": "force_ask",
                "read an edit-ask directory": "auto_approve",
                "read elsewhere": "ask",
            },
        )

    def test_antigravity_hook_decides_web_search(self) -> None:
        """Antigravity has no permission action for web search, so the hook
        carries the decision; an allow is left to Antigravity."""
        for websearch, expected in (
            ("deny", "deny"),
            ("ask", "force_ask"),
            ("allow", "allow"),
        ):
            with self.subTest(websearch):
                config_root, home = self.new_roots()
                write_permissions(config_root, tools={"websearch": websearch})

                run_sync(config_root=config_root, home=home)

                hooks = load_json(home / ".gemini/config/hooks.json")
                (hook,) = hooks["coding-agents"]["PreToolUse"]
                self.assertRegex("search_web", f"^({hook['matcher']})$")
                event = {"toolCall": {"name": "search_web", "args": {"query": "x"}}}
                output = subprocess.run(
                    hook["hooks"][0]["command"],
                    shell=True,
                    input=json.dumps(event),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                self.assertEqual(json.loads(output)["decision"], expected)


class NativeOwnershipTests(SyncCase):
    """A generated list owns its own entries; tool-added entries survive."""

    def test_tool_added_entry_survives_and_only_generated_entries_are_pruned(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, secret_names=["FIRST_TOKEN", "SECOND_TOKEN"])
        run_sync(config_root=config_root, home=home)
        settings = home / ".claude" / "settings.json"
        document = json.loads(settings.read_text())
        document["permissions"]["deny"].append("Bash(npm publish)")
        write(settings, json.dumps(document))

        write_permissions(config_root, secret_names=["FIRST_TOKEN"])
        run_sync(config_root=config_root, home=home)

        deny = json.loads(settings.read_text())["permissions"]["deny"]
        self.assertEqual(deny, ["Bash(npm publish)", "Bash(*FIRST_TOKEN*)"])
        self.assertEqual(run_sync(config_root=config_root, home=home), ())

    def test_opencode_json_keeps_unowned_content_and_prunes_only_what_it_owns(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write(config_root / "rules" / "a.md", source_doc("rule", "Rule A\n"))
        write(config_root / "rules" / "b.md", source_doc("rule", "Rule B\n"))
        write_permissions(config_root, allow=[["git", "status"]])
        patch = config_root / "patches" / "opencode.yaml"
        write(patch, "extend:\n  /instructions: [extra/*.md]\n")
        config_path = home / ".config" / "opencode" / "opencode.json"
        unowned = {
            "$schema": "https://opencode.ai/config.json",
            "share": "manual",
            "permission": {"bash": "deny", "read": "allow"},
            "plugin": ["opencode-scheduler"],
        }
        write(config_path, json.dumps({**unowned, "instructions": ["old-rule"]}))

        run_sync(config_root=config_root, home=home)

        generated = load_json(config_path)
        self.assertEqual(
            generated.pop("permissions"),
            [
                {"action": action, "resource": "*", "effect": "ask"}
                for action in ("shell", "read", "edit")
            ],
        )
        self.assertEqual(
            generated,
            {
                **unowned,
                "instructions": [
                    "old-rule",
                    "~/.config/opencode/rules/*.md",
                    "extra/*.md",
                ],
            },
        )
        self.assertEqual(
            [(home / f".config/opencode/rules/{name}.md").read_text() for name in "ab"],
            ["Rule A\n", "Rule B\n"],
        )
        self.assertFalse((home / ".config/opencode/AGENTS.md").exists())

        patch.unlink()
        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            load_json(config_path)["instructions"],
            ["old-rule", "~/.config/opencode/rules/*.md"],
        )

    def test_caches_a_skill_leaves_behind_are_neither_drift_nor_a_conflict(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        skill = config_root / "skills" / "tool" / "SKILL.md"
        write(skill, source_doc("skill", "body\n"))
        write(skill.parent / "run.py", "print('hi')\n")
        run_sync(config_root=config_root, home=home)
        deployed = home / ".claude" / "skills" / "tool"
        write(deployed / "__pycache__" / "run.cpython-314.pyc", "bytecode")
        write(deployed / ".DS_Store", "finder")

        self.assertEqual(run_sync(config_root=config_root, home=home, check=True), ())
        run_sync(config_root=config_root, home=home)
        self.assertTrue((deployed / "__pycache__" / "run.cpython-314.pyc").exists())

        skill.unlink()
        (skill.parent / "run.py").unlink()
        run_sync(config_root=config_root, home=home)
        self.assertFalse(deployed.exists())

    def test_a_removed_source_prunes_what_it_generated_and_nothing_else(self) -> None:
        config_root, home = self.new_roots()
        write(home / ".claude/rules/manual.md", "manual\n")
        write(
            config_root / "rules" / "x.md",
            source_doc(
                "rule",
                "body\n",
                extra={"codex:rules": [{"pattern": ["x"], "decision": "prompt"}]},
            ),
        )
        write(
            config_root / "skills" / "s1" / "SKILL.md",
            source_doc("skill", "body\n", description="skill"),
        )
        write(
            config_root / "agents" / "a.md",
            source_doc("agent", "body\n", description="Agent A"),
        )
        write(
            config_root / "commands" / "c.md",
            source_doc("command", "body\n", description="Command C"),
        )
        generated = (
            ".claude/rules/x.md",
            ".codex/rules/coding-agents.rules",
            ".claude/skills/s1",
            ".claude/agents/a.md",
            ".codex/agents/a.toml",
            ".config/opencode/commands/c.md",
            ".claude/skills/c",
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(existing(home, generated), list(generated))

        (config_root / "rules" / "x.md").unlink()
        shutil.rmtree(config_root / "skills" / "s1")
        (config_root / "agents" / "a.md").unlink()
        shutil.rmtree(config_root / "commands")
        run_sync(config_root=config_root, home=home)

        self.assertEqual(existing(home, generated), [])
        self.assertEqual((home / ".claude/rules/manual.md").read_text(), "manual\n")
        for managed in (home / ".config/opencode/commands", home / ".claude/skills"):
            self.assertEqual(
                load_json(managed / ".coding-agents-managed.json")["entries"], {}
            )

    def test_only_on_global_retires_excluded_host_files(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "global" / "AGENTS.md",
            source_doc("global", "Shared global\n"),
        )
        run_sync(config_root=config_root, home=home)
        self.assertEqual(
            (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"),
            "Shared global\n",
        )
        self.assertEqual(
            (home / ".config" / "opencode" / "AGENTS.md").read_text(encoding="utf-8"),
            "Shared global\n",
        )

        write(
            config_root / "global" / "AGENTS.md",
            source_doc(
                "global",
                "Shared global\n",
                extra={"only": ["codex"]},
            ),
        )
        run_sync(config_root=config_root, home=home)

        self.assertFalse((home / ".claude" / "CLAUDE.md").exists())
        self.assertFalse((home / ".config" / "opencode" / "AGENTS.md").exists())
        self.assertTrue((home / ".codex" / "AGENTS.md").exists())

    def test_a_disabled_source_retires_its_deployed_copy(self) -> None:
        # kind: (source, its Claude output); a command reaches Claude as a skill.
        cases = {
            "global": ("global/AGENTS.md", ".claude/CLAUDE.md"),
            "rule": ("rules/paused.md", ".claude/rules/paused.md"),
            "skill": ("skills/paused/SKILL.md", ".claude/skills/paused/SKILL.md"),
            "command": ("commands/paused.md", ".claude/skills/paused/SKILL.md"),
            "agent": ("agents/paused.md", ".claude/agents/paused.md"),
        }
        for kind, (source, output) in cases.items():
            with self.subTest(kind):
                config_root, home = self.new_roots()
                write(config_root / source, source_doc(kind, "Body\n", description="P"))
                run_sync(config_root=config_root, home=home)
                self.assertTrue((home / output).exists())

                write(
                    config_root / source,
                    source_doc(
                        kind, "Body\n", description="P", extra={"enabled": False}
                    ),
                )
                run_sync(config_root=config_root, home=home)

                self.assertFalse((home / output).exists())


class PermissionProjectionTests(SyncCase):
    def test_command_rules_reach_shell_unwrap_as_written_not_claudes_settings(
        self,
    ) -> None:
        """shell-unwrap's hook is Claude's whole command policy. Claude has no
        unmatched-command setting, so an allow lands as its bare `Bash` rule,
        for a command the hook leaves to it."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["kube", "get"]],
            ask=[{"prefix": ["fd"], "tail": ["-x"]}],
            deny=[
                {"prefix": ["kube", "apply"], "reason": "use plan"},
                {"exact": ["kube", "wipe"]},
                {"prefix": ["kube"], "text": [" --force"]},
            ],
            options={"kube": ["--context"]},
            unmatched="allow",
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            claude_settings(home)["permissions"], {"allow": ["Bash"], "ask": []}
        )
        self.assertEqual(
            load_json(home / ".claude/shell-unwrap.json")["commands"],
            {
                "allow": [{"command": "kube", "subcommand": ["get"]}],
                "ask": [{"command": "fd", "tail": [["-x"]]}],
                "deny": [
                    {"command": "kube", "text": [" --force"]},
                    {"command": "kube", "subcommand": ["apply"], "reason": "use plan"},
                    {"command": "kube", "subcommand": ["wipe"], "exact": True},
                ],
                "options": {"kube": ["--context"]},
                "unmatched": "allow",
            },
        )

    def test_unmatched_sandbox_runs_unlisted_commands_where_a_sandbox_exists(
        self,
    ) -> None:
        """Claude gets no bare `Bash` allow but its sandbox, auto-allowing what
        runs inside it; Codex needs no omit, since its own sandbox runs an
        unlisted command."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["kubectl", "get"]],
            deny=[["kubectl", "apply"]],
            unmatched="sandbox",
        )

        run_sync(config_root=config_root, home=home)

        claude = claude_settings(home)
        self.assertEqual(claude["permissions"]["allow"], [])
        self.assertEqual(
            claude["sandbox"], {"enabled": True, "autoAllowBashIfSandboxed": True}
        )
        self.assertIn(
            'default_permissions = "coding-agents"',
            (home / ".codex/config.toml").read_text(),
        )

    def test_unmatched_sandbox_refuses_codex_full_access(self) -> None:
        """A profile with no sandbox would run every unlisted command freely."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["kubectl", "get"]],
            unmatched="sandbox",
            targets={
                "codex": {"native": {"default_permissions": ":danger-full-access"}}
            },
        )

        with self.assertRaisesRegex(ValueError, "danger-full-access turns off"):
            run_sync(config_root=config_root, home=home)

    def test_the_no_op_builtin_is_a_command_but_a_drive_path_is_not(self) -> None:
        """`:` may name a command; a colon elsewhere, as in `C:/x`, may not."""
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[[":"]])

        run_sync(config_root=config_root, home=home)

        write_permissions(config_root, allow=[["C:/x"]])
        with self.assertRaisesRegex(ValueError, "should match pattern"):
            run_sync(config_root=config_root, home=home)

    def test_shell_unwrap_is_the_whole_shell_policy_on_opencode_and_pi(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            ask=[["rmdir"]],
            deny=[{"prefix": ["find"], "reason": "use fd"}, ["shred"]],
            wrappers=["timeout", "mywrap"],
            secret_names=["EXAMPLE_TOKEN"],
            unmatched="allow",
        )

        run_sync(config_root=config_root, home=home)

        opencode_root = home / ".config/opencode"
        pi_root = home / ".pi/agent/extensions/shell-unwrap"
        self.assertEqual(
            [
                rule
                for rule in opencode_config(home)["permissions"]
                if rule["action"] == "shell"
            ],
            [{"action": "shell", "resource": "*", "effect": "ask"}],
        )
        # Nothing here needs Pi's permission package.
        self.assertFalse((home / ".pi/agent/extensions/pi-permission-system").exists())
        # Pi reads its skills and packages with the `read` tool.
        pi_reads = [
            f"Read(/{home.as_posix()}/.pi/agent/{name}/**)"
            for name in ("skills", "npm")
        ]
        for directory, plugin_name, plugin in (
            (opencode_root, "plugins/shell-unwrap.js", UNWRAP_PLUGIN),
            (pi_root, "index.js", UNWRAP_EXTENSION),
        ):
            with self.subTest(directory=directory.name):
                self.assertEqual(
                    (directory / plugin_name).read_bytes(), plugin.read_bytes()
                )
                binary = directory / UNWRAP_NAME
                self.assertEqual(binary.read_bytes(), unwrap_binary_path().read_bytes())
                self.assertTrue(os.access(binary, os.X_OK))
                document = load_json(directory / "shell-unwrap.json")
                expected = claude_settings(home)["permissions"]
                if directory == pi_root:
                    expected = {**expected, "allow": [*expected["allow"], *pi_reads]}
                self.assertEqual(document["permissions"], expected)
                self.assertEqual(
                    document["commands"],
                    load_json(home / ".claude/shell-unwrap.json")["commands"],
                )

    def test_the_installed_opencode_binary_judges_commands_by_the_source_rules(
        self,
    ) -> None:
        main = permission_files(
            allow=[
                ["git", "status"],
                ["git", "push"],
                ["gcloud", "config"],
                ["kubectl", "get"],
                ["tool", "post", "/api/search"],
                [":"],
            ],
            ask=[
                ["rmdir"],
                ["git", "push", "--force-with-lease"],
                {"prefix": ["kubectl", "get", "secret"], "text": ["yaml"]},
            ],
            deny=[
                {"prefix": ["find"], "reason": "use fd"},
                ["shred"],
                ["git", "push", "--force"],
                ["gcloud", "auth", "print-access-token"],
            ],
            wrappers=["timeout"],
        )
        scenarios = {
            "rules": (
                main,
                {
                    "git status": "allow",
                    "git -C repo status --short": "allow",
                    "git -c core.pager=x status": "ask",
                    "git push": "allow",
                    "git push --force-with-lease": "ask",
                    "git push --force": "deny",
                    "GIT_TRACE=1 git push --force": "deny",
                    "timeout 5 git push --force": "deny",
                    "gcloud config list": "allow",
                    "timeout 5 gcloud auth print-access-token": "deny",
                    "find . -delete": "deny",
                    "/usr/bin/shred f": "deny",
                    "rmdir build": "ask",
                    "timeout 5 rmdir build": "ask",
                    "kubectl get pods": "allow",
                    "kubectl get secret db -oyaml": "ask",
                    "tool post '/api/search' --json {}": "allow",
                    ": x": "allow",
                    "mystery": "ask",
                },
            ),
            "unmatched allow": (
                permission_files(
                    allow=[["kubectl", "get"]],
                    deny=[["kubectl", "apply"]],
                    unmatched="allow",
                ),
                {
                    "anything at all": "allow",
                    "kubectl get pods": "allow",
                    "kubectl apply -f x.yaml": "deny",
                },
            ),
            "a tail narrows an allow into a guard": (
                permission_files(
                    allow=[["fd"], ["gh", "api"]],
                    ask=[
                        {"prefix": ["fd"], "tail": ["-x", "--exec"]},
                        {"prefix": ["gh", "api"], "tail": [["-X", "DELETE"]]},
                    ],
                ),
                {
                    "fd pattern": "allow",
                    "fd pattern -x wc": "ask",
                    # A guard sequence may end the command.
                    "fd pattern --exec": "ask",
                    "gh api repos": "allow",
                    "gh api repos -X DELETE": "ask",
                },
            ),
            "tail and text narrow a grant too": (
                permission_files(
                    allow=[
                        {"prefix": ["mytool", "run"], "tail": [["--dry-run"]]},
                        {"prefix": ["othertool"], "text": ["--check"]},
                    ],
                    deny=[{"prefix": ["othertool"], "text": [" -T", " --user "]}],
                ),
                {
                    "mytool run --dry-run now": "allow",
                    "mytool run now": "ask",
                    "othertool --check": "allow",
                    # A leading space anchors the text to a word boundary, and
                    # a trailing one also matches the end of the command.
                    "othertool --check -T x": "deny",
                    "othertool --check --user": "deny",
                },
            ),
            "an allow carries only declared options, a guard any": (
                permission_files(
                    allow=[["kube", "get"]],
                    deny=[["kube", "apply"]],
                    options={"kube": ["--context"]},
                ),
                {
                    "kube --context=prod get pods": "allow",
                    "kube --context prod get pods": "allow",
                    "kube --other get pods": "ask",
                    "kube --other apply x": "deny",
                    "kube apply": "deny",
                },
            ),
            "a guard stands behind a wrapper shell-unwrap does not know": (
                permission_files(
                    allow=[["tool", "status"]],
                    deny=[["shred"]],
                    wrappers=["timeout", "samply", "mywrap"],
                ),
                {
                    "mywrap shred f": "deny",
                    "mywrap -n 1 shred f": "deny",
                    "samply record shred f": "deny",
                    "timeout 5 tool status": "allow",
                    # A wrapper allow would match any payload it carries.
                    "mywrap tool status": "ask",
                },
            ),
            "a home program in each spelling agents type": (
                permission_files(allow=[["~/bin/tool", "status"]]),
                {
                    "~/bin/tool status": "allow",
                    "$HOME/bin/tool status": "allow",
                    "~/bin/other status": "ask",
                },
            ),
        }
        for name, (files, expected) in scenarios.items():
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_files(config_root, files)
                run_sync(config_root=config_root, home=home)

                judgments = shell_unwrap_judgments(home, expected)

                self.assertEqual(
                    {
                        command: verdict["decision"]
                        for command, verdict in judgments.items()
                    },
                    expected,
                )
                if "find . -delete" in judgments:
                    self.assertIn("use fd", judgments["find . -delete"]["reason"])

    def test_secret_names_and_workspace_directories_reach_claude_and_opencode(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            secret_names=["EXAMPLE_TOKEN"],
            workspace={"allow": ["~/Developer"], "deny": ["~/.ssh"]},
        )

        run_sync(config_root=config_root, home=home)

        # No rule: OpenCode's own ask default and built-in allows stand where
        # the plugin does not decide. It decides each directory OpenCode
        # names as `<directory>/*`.
        self.assertEqual(
            opencode_rules(opencode_config(home), "external_directory"), {}
        )
        self.assertEqual(
            opencode_file_judgments(
                home, {"~/Developer/*": False, "~/.ssh/*": False, "/srv/*": False}
            ),
            {"~/Developer/*": "allow", "~/.ssh/*": "deny", "/srv/*": "ask"},
        )
        claude = claude_settings(home)
        self.assertIn("Bash(*EXAMPLE_TOKEN*)", claude["permissions"]["deny"])
        self.assertEqual(
            claude["sandbox"],
            {"credentials": {"envVars": [{"name": "EXAMPLE_TOKEN", "mode": "deny"}]}},
        )
        self.assertEqual(
            claude["permissions"]["additionalDirectories"], ["~/Developer"]
        )
        self.assertIn("Read(~/.ssh/**)", claude["permissions"]["deny"])

    def test_codex_policy_selects_a_built_in_profile(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            secret_paths=["~/.aws/credentials"],
            targets={
                "codex": {"native": {"default_permissions": ":danger-full-access"}}
            },
        )

        run_sync(config_root=config_root, home=home)

        codex = tomllib.loads((home / ".codex/config.toml").read_text())
        self.assertEqual(codex["default_permissions"], ":danger-full-access")
        self.assertEqual(
            codex["permissions"]["coding-agents"]["filesystem"],
            {str(home / ".aws/credentials"): "deny"},
        )

    @mock.patch("coding_agents_sync.targets.codex.LINUX", True)
    def test_codex_linux_denies_siblings_without_duplicate_mounts(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            secret_paths=["~/cloud/auth", "~/cloud/token", "~/cache/**"],
        )
        run_sync(config_root=config_root, home=home)
        codex = tomllib.loads((home / ".codex/config.toml").read_text())
        self.assertEqual(
            codex["permissions"]["coding-agents"]["filesystem"],
            {
                str(home / "cloud/[a]uth"): "deny",
                str(home / "cloud/[t]oken"): "deny",
                str(home / "cache/**"): "deny",
                "glob_scan_max_depth": 8,
            },
        )

    @mock.patch("coding_agents_sync.targets.codex.LINUX", True)
    def test_denied_paths_reach_every_anchor_each_target_checks(self) -> None:
        """Claude anchors a bare pattern at the cwd, so `**/x` goes root
        absolute. OpenCode checks files inside the session directory by their
        relative path, which neither `**/x` nor an expanded `~/x` matches."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            tools={"read": "allow", "edit": "allow"},
            secret_paths=["**/.env", "~/.aws/credentials"],
            secret_names=["EXAMPLE_TOKEN"],
            workspace={"allow": ["~/Developer"], "deny": ["~/.ssh"]},
        )

        run_sync(config_root=config_root, home=home)

        claude = claude_settings(home)
        deny = claude["permissions"]["deny"]
        for rule in (
            "Read(//**/.env)",
            "Edit(//**/.env)",
            "Read(~/.aws/credentials)",
            "Edit(~/.ssh/**)",
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, deny)
        self.assertIn("Edit(~/Developer/**)", claude["permissions"]["allow"])
        self.assertNotIn("Read(//**)", claude["permissions"]["allow"])
        # Codex selects a profile on its workspace sandbox: allowed
        # directories are writable, recursive scans start below the root.
        codex = tomllib.loads((home / ".codex/config.toml").read_text())
        self.assertEqual(codex["default_permissions"], "coding-agents")
        self.assertNotIn("approval_policy", codex)
        self.assertEqual(
            codex["shell_environment_policy"], {"exclude": ["EXAMPLE_TOKEN"]}
        )
        self.assertEqual(
            codex["permissions"]["coding-agents"],
            {
                "description": "permissions",
                "extends": ":workspace",
                "filesystem": {
                    str(home / "Developer"): "write",
                    str(home / ".ssh"): "deny",
                    str(home / "**/.env"): "deny",
                    ":project_roots": {"**/.env": "deny"},
                    "glob_scan_max_depth": 8,
                    str(home / ".aws/credentials"): "deny",
                },
            },
        )

        # OpenCode's read and edit rules only ask; its plugin decides each
        # file by the same path rules, however OpenCode spells the path.
        self.assertEqual(opencode_rules(opencode_config(home), "read"), {"*": "ask"})
        self.assertEqual(
            opencode_file_judgments(
                home,
                {
                    "src/a.txt": False,
                    ".env": False,
                    "nested/.env": False,
                    "~/Developer/other/.env": False,
                    "~/.aws/credentials": False,
                    "~/.ssh/id_ed25519": False,
                },
            ),
            {
                "src/a.txt": "allow",
                ".env": "deny",
                "nested/.env": "deny",
                "~/Developer/other/.env": "deny",
                "~/.aws/credentials": "deny",
                "~/.ssh/id_ed25519": "deny",
            },
        )

    def test_workspace_directories_reach_each_target(self) -> None:
        """A Windows directory outside the home is spelled `C:/x`, which Claude
        matches in its POSIX form `//c/x`; an unmatched `allow` opens every
        directory except the denied ones, and an `ask` directory asks on Claude
        and, through its plugin, on OpenCode, whose only native rule is the
        allow of every directory."""
        rows = (
            (
                "windows drive directories",
                {"workspace": {"allow": ["C:/mise"], "deny": ["D:/vault"]}},
                {
                    "allow": ["Edit(**)", "Read(**)", "Edit(//c/mise/**)"],
                    "ask": [],
                    "deny": ["Read(//d/vault/**)", "Edit(//d/vault/**)"],
                    "additionalDirectories": ["C:/mise"],
                },
                {},
                {"C:/mise": "write", "D:/vault": "deny"},
            ),
            (
                "unmatched allow with a denied directory",
                {"workspace": {"unmatched": "allow", "deny": ["~/.ssh"]}},
                {
                    "allow": ["Edit(**)", "Read(**)", "Read(//**)", "Edit(//**)"],
                    "ask": [],
                    "deny": ["Read(~/.ssh/**)", "Edit(~/.ssh/**)"],
                },
                {"*": "allow"},
                {":root": "write", "~/.ssh": "deny"},
            ),
            (
                "unmatched allow with an ask directory",
                {"workspace": {"unmatched": "allow", "ask": ["~/review"]}},
                {
                    "allow": ["Edit(**)", "Read(**)", "Read(//**)", "Edit(//**)"],
                    "ask": ["Read(~/review/**)", "Edit(~/review/**)"],
                },
                {"*": "allow"},
                {":root": "write"},
            ),
        )
        for name, rules, claude, opencode, codex in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_permissions(
                    config_root, tools={"read": "allow", "edit": "allow"}, **rules
                )

                run_sync(config_root=config_root, home=home)

                self.assertEqual(claude_settings(home)["permissions"], claude)
                self.assertEqual(
                    opencode_rules(opencode_config(home), "external_directory"),
                    opencode,
                )
                filesystem = tomllib.loads((home / ".codex/config.toml").read_text())[
                    "permissions"
                ]["coding-agents"]["filesystem"]
                self.assertEqual(
                    {
                        path.replace(str(home), "~"): access
                        for path, access in filesystem.items()
                    },
                    codex,
                )

    def test_edit_ask_directories_ask_for_edits_and_keep_reads(self) -> None:
        """A directory inside an allowed root asks before an edit on Claude,
        OpenCode and Pi, and is read-only in Codex's sandbox, which cannot ask;
        reading it stays allowed."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            tools={"read": "allow", "edit": "allow", "write": "allow"},
            workspace={"allow": ["~/.claude"], "edit_ask": ["~/.claude/skills"]},
        )

        run_sync(config_root=config_root, home=home)

        claude = claude_settings(home)["permissions"]
        self.assertIn("Edit(~/.claude/**)", claude["allow"])
        self.assertEqual(claude["ask"], ["Edit(~/.claude/skills/**)"])
        self.assertEqual(claude["additionalDirectories"], ["~/.claude"])
        self.assertEqual(opencode_rules(opencode_config(home), "edit"), {"*": "ask"})
        self.assertEqual(
            opencode_file_judgments(
                home, {"~/.claude/a.md": True, "~/.claude/skills/a/SKILL.md": True}
            ),
            {"~/.claude/a.md": "allow", "~/.claude/skills/a/SKILL.md": "ask"},
        )
        self.assertEqual(
            opencode_file_judgments(home, {"~/.claude/skills/a/SKILL.md": False}),
            {"~/.claude/skills/a/SKILL.md": "allow"},
        )
        filesystem = tomllib.loads((home / ".codex/config.toml").read_text())[
            "permissions"
        ]["coding-agents"]["filesystem"]
        self.assertEqual(
            {
                path.replace(str(home), "~"): access
                for path, access in filesystem.items()
            },
            {"~/.claude": "write", "~/.claude/skills": "read"},
        )
        self.assertEqual(
            pi_file_judgments(
                home,
                {
                    ("~/.claude/skills/x/SKILL.md", True): "ask",
                    ("~/.claude/skills/x/SKILL.md", False): "allow",
                    ("~/.claude/settings.json", True): "allow",
                },
            ),
            {},
        )

    def test_tool_decisions_fold_onto_each_targets_gates(self) -> None:
        """Write(**) parses on Claude but never matches, and OpenCode's write
        tool asks for `edit`, so both targets fold `write` onto `edit` and keep
        the stricter decision. OpenCode's plugin gives it for an edit; with no
        decision, an edit asks."""
        rows = (
            (
                "edit and write allowed",
                {"edit": "allow", "write": "allow"},
                {"allow": ["Edit(**)"], "ask": []},
                "allow",
                None,
            ),
            (
                "edit allowed and write denied",
                {"edit": "allow", "write": "deny"},
                {"allow": [], "ask": [], "deny": ["Edit(**)"]},
                "deny",
                None,
            ),
            (
                "web search denied",
                {"websearch": "deny"},
                {"allow": [], "ask": [], "deny": ["WebSearch(*)"]},
                "ask",
                "disabled",
            ),
        )
        for name, tools, claude, opencode_edit, codex_web_search in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_permissions(config_root, tools=tools)

                run_sync(config_root=config_root, home=home)

                config = opencode_config(home)
                self.assertEqual(claude_settings(home)["permissions"], claude)
                self.assertEqual(opencode_rules(config, "edit"), {"*": "ask"})
                self.assertEqual(opencode_rules(config, "write"), {})
                self.assertEqual(
                    opencode_file_judgments(home, {"src/a.py": True}),
                    {"src/a.py": opencode_edit},
                )
                codex = tomllib.loads((home / ".codex/config.toml").read_text())
                self.assertEqual(codex.get("web_search"), codex_web_search)

    def test_codex_receives_asks_as_prompt_and_denies_as_forbidden(self) -> None:
        """Asks and denies land as native prefixes beside the hand-authored
        Starlark.

        Codex exec policy has no wildcards and lapses entirely on any `$VAR`
        or substitution, so it is not a containment boundary; a prefix still
        governs the plain spelling. Allows stay with the sandbox, because a
        Codex allow rule runs outside it. A deny with no prefix form lands in
        shell-unwrap's hook instead, which denies every peeled spelling.
        """
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            ask=[["rmdir"]],
            deny=[
                ["shred"],
                {"prefix": ["gh", "auth", "status"], "tail": ["-t"]},
                {"prefix": ["rg"], "text": "--pre"},
                {"exact": ["ls"]},
            ],
            wrappers=["env"],
            secret_paths=["**/.env"],
            secret_names=["EXAMPLE_TOKEN"],
        )
        write(
            config_root / "rules" / "python.md",
            source_doc(
                "rule",
                "Rule body\n",
                extra={
                    "codex:rules": [
                        {"pattern": ["python"], "decision": "prompt"},
                    ]
                },
            ),
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            run_sync(config_root=config_root, home=home)

        codex_rules = (home / ".codex/rules/coding-agents.rules").read_text()
        self.assertIn('pattern=["python"]', codex_rules)
        for present in (
            'prefix_rule(pattern=["shred"], decision="forbidden")',
            'prefix_rule(pattern=["env", "shred"], decision="forbidden")',
            'pattern=["gh", "auth", "status", "-t"], decision="forbidden"',
            'prefix_rule(pattern=["rmdir"], decision="prompt")',
            'prefix_rule(pattern=["env", "rmdir"], decision="prompt")',
        ):
            with self.subTest(present=present):
                self.assertIn(present, codex_rules)
        for absent in ("git", "rg", "ls", "EXAMPLE_TOKEN", ".env"):
            with self.subTest(absent=absent):
                self.assertNotIn(f'"{absent}"', codex_rules)
        self.assertNotIn("Codex prefix rules", stderr.getvalue())
        self.assertEqual(
            load_json(home / ".codex/hooks/shell-unwrap.json")["commands"],
            load_json(home / ".claude/shell-unwrap.json")["commands"],
        )
        config = tomllib.loads((home / ".codex/config.toml").read_text())
        (hook,) = config["hooks"]["PreToolUse"]
        self.assertEqual(hook["matcher"], "Bash")
        script = home / ".codex/hooks" / UNWRAP_NAME
        self.assertIn(f"{script} codex", hook["hooks"][0]["command"])
        self.assertIn('"permissionDecision": "deny"', hook["hooks"][0]["command"])
        # The deployed PermissionRequest hook, run as Codex runs it, approves
        # an allowed command that must leave the sandbox and leaves an ask
        # to Codex's prompt.
        (request,) = config["hooks"]["PermissionRequest"]
        answers = {
            command: subprocess.run(
                request["hooks"][0]["command"],
                shell=True,
                input=json.dumps(
                    {"tool_name": "Bash", "tool_input": {"command": command}}
                ),
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for command in ("git status", "rmdir build")
        }
        self.assertIn('"behavior":"allow"', answers["git status"])
        self.assertEqual(answers["rmdir build"], "")
        self.assertEqual(script.read_bytes(), unwrap_binary_path().read_bytes())
        self.assertTrue(os.access(script, os.X_OK))

    def test_unwrap_command_runs_the_binary_and_passes_in_bypass(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            # Prints its host, or fails as a missing or broken binary would.
            binary = root / "shell-unwrap"
            binary.write_text(
                '#!/bin/sh\ncat >/dev/null\n[ -z "$FAIL" ] && echo "$1"\n'
            )
            binary.chmod(0o755)
            command = unwrap_command(
                str(binary), "claude", {"decision": "ask"}, silent_in_bypass=True
            )

            def run(mode: str, *, fail: bool) -> str:
                event = json.dumps({"permission_mode": mode}, separators=(",", ":"))
                env = {"PATH": "/usr/bin:/bin"} | ({"FAIL": "1"} if fail else {})
                return subprocess.run(
                    ["/bin/sh", "-c", command],
                    input=event,
                    env=env,
                    cwd=root,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout

            self.assertEqual(run("default", fail=False), "claude\n")
            self.assertEqual(run("default", fail=True), '{"decision": "ask"}')
            self.assertEqual(run("bypassPermissions", fail=True), "")

    def test_an_ask_codex_cannot_hold_warns_that_it_falls_to_the_approval_flow(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["tool", "status"]],
            ask=[{"prefix": ["tool", "status"], "text": ["--ignored"]}],
        )

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            run_sync(config_root=config_root, home=home)

        self.assertEqual(
            stderr.getvalue().replace(str(config_root), "<config>").splitlines(),
            [codex_ask_warning("tool status")],
        )

    def test_codex_rules_share_alternatives_across_wrappers_and_siblings(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            ask=[["git", "push"]],
            deny=[
                ["aws", "configure", "get"],
                ["aws", "configure", "export-credentials"],
                {"prefix": ["aws", "sso"], "reason": "use SSO"},
                {"prefix": ["git", "push"], "tail": ["-f", "--force"]},
                # Codex matches the text typed, so a home path has two spellings.
                ["~/bin/wipe", "all"],
            ],
            wrappers=["nohup", "env"],
        )
        run_sync(config_root=config_root, home=home)
        wipe = f'["~/bin/wipe", "{home.as_posix()}/bin/wipe"], "all"'

        self.assertEqual(
            (home / ".codex/rules/coding-agents.rules").read_text(),
            "# Generated by coding-agents sync\n"
            'prefix_rule(pattern=["aws", "configure", ["export-credentials", '
            '"get"]], decision="forbidden")\n'
            'prefix_rule(pattern=["aws", "sso"], decision="forbidden", '
            'justification="use SSO")\n'
            'prefix_rule(pattern=[["env", "nohup"], "aws", "configure", '
            '["export-credentials", "get"]], decision="forbidden")\n'
            'prefix_rule(pattern=[["env", "nohup"], "aws", "sso"], '
            'decision="forbidden", justification="use SSO")\n'
            'prefix_rule(pattern=[["env", "nohup"], "git", "push"], '
            'decision="prompt")\n'
            'prefix_rule(pattern=[["env", "nohup"], "git", "push", '
            '["--force", "-f"]], decision="forbidden")\n'
            f'prefix_rule(pattern=[["env", "nohup"], {wipe}], decision="forbidden")\n'
            'prefix_rule(pattern=["git", "push"], decision="prompt")\n'
            'prefix_rule(pattern=["git", "push", ["--force", "-f"]], '
            'decision="forbidden")\n'
            f'prefix_rule(pattern=[{wipe}], decision="forbidden")\n',
        )

    def test_local_command_fragments_merge_and_are_validated(self) -> None:
        """Work-specific commands stay out of committed sources.

        Local fragments are the replacement for the closed patch route, so
        they must reach every target and share the overlap invariant.
        """
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        local = config_root / "permissions.local"
        write(
            local / "local.yaml",
            "options:\n"
            "  local-tool: [--profile]\n"
            "allow:\n"
            "- [local-tool, status]\n"
            "ask:\n"
            "- prefix: local-tool status\n"
            "  tail: [[--destroy]]\n"
            "deny:\n"
            "- [local-tool, wipe]\n",
        )

        run_sync(config_root=config_root, home=home)

        status = {"command": "local-tool", "subcommand": ["status"]}
        self.assertEqual(
            load_json(home / ".claude/shell-unwrap.json")["commands"],
            {
                "allow": [{"command": "git", "subcommand": ["status"]}, status],
                "ask": [{**status, "tail": [["--destroy"]]}],
                "deny": [{"command": "local-tool", "subcommand": ["wipe"]}],
                "options": {
                    "git": ["-C", "--no-pager"],
                    "local-tool": ["--profile"],
                },
            },
        )

    def test_a_disabled_command_fragment_contributes_no_rules(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        write(
            config_root / "permissions.local/paused.yaml",
            "enabled: false\nallow:\n- [local-tool, status]\n",
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            load_json(home / ".claude/shell-unwrap.json")["commands"]["allow"],
            [{"command": "git", "subcommand": ["status"]}],
        )

    def test_command_sources_that_owe_no_omission_sync(self) -> None:
        rows = (
            (
                "a fragment whose rules are all templated away",
                {
                    "permissions/policy.yaml": permission_policy_doc(),
                    "permissions/commands/empty.yaml": "# Every rule is gone here.\n",
                },
            ),
            (
                # Codex projects a deny, so a deny fragment owes no target an
                # omission.
                "a deny fragment",
                {
                    "permissions/policy.yaml": permission_policy_doc(),
                    "permissions/commands/nonempty.yaml": "deny: [[git, push]]\n",
                },
            ),
            (
                "file tool allows",
                {
                    "permissions/policy.yaml": (
                        "tools: {read: allow, edit: allow, write: allow}\n"
                    )
                },
            ),
        )
        for name, files in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_files(config_root, files)

                self.assertEqual(run_sync(config_root=config_root, home=home), ())

                self.assertTrue((home / ".claude/settings.json").exists())

    def test_a_patch_adds_to_generated_native_files(self) -> None:
        """A patch contributes freely where it does not clash, and the generated
        entries survive it: extending adds to the compiler's list rather than
        replacing it, and an overlay adds rather than clashes."""
        git_status = {"allow": [["tool", "status"]]}
        netrc = (
            "extend:\n  /permissions:\n  - {action: external_directory,"
            " resource: '~/.netrc', effect: %s}\n"
        )
        rows = (
            (
                # Tool and MCP grants have no portable schema, so a patch owns them.
                "claude tool and mcp grants",
                git_status,
                "claude-settings",
                "extend:\n  /permissions/allow: [WebFetch(*), mcp__github__get_me]\n",
                lambda home: claude_settings(home)["permissions"]["allow"],
                ["WebFetch(*)", "mcp__github__get_me"],
            ),
            (
                "claude command denials",
                git_status,
                "claude-settings",
                "extend:\n  /permissions/deny: [Bash(cat ~/.netrc)]\n",
                lambda home: claude_settings(home)["permissions"]["deny"],
                ["Bash(cat ~/.netrc)"],
            ),
            *(
                (
                    f"opencode external directory {decision}",
                    {**git_status, "workspace": {"allow": ["~/Developer"], "ask": []}},
                    "opencode",
                    netrc % decision,
                    lambda home: opencode_rules(
                        opencode_config(home), "external_directory"
                    ),
                    {"~/.netrc": decision},
                )
                for decision in ("deny", "allow")
            ),
        )
        for name, rules, patch, text, read, expected in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write_permissions(config_root, **rules)
                write(config_root / "patches" / f"{patch}.yaml", text)

                run_sync(config_root=config_root, home=home)

                self.assertEqual(read(home), expected)

    def test_shell_unwrap_hook_carries_deny_reasons_beside_foreign_hooks(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        settings = home / ".claude/settings.json"
        foreign = {"matcher": "Write", "hooks": [{"type": "command", "command": "x"}]}
        write(settings, json.dumps({"hooks": {"PreToolUse": [foreign]}}))
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            deny=[{"prefix": ["find"], "reason": "use fd"}, ["rm"]],
            wrappers=["timeout"],
        )
        run_sync(config_root=config_root, home=home)

        script = home / ".claude/hooks" / UNWRAP_NAME
        self.assertEqual(script.read_bytes(), unwrap_binary_path().read_bytes())
        self.assertTrue(os.access(script, os.X_OK))
        hooks = claude_settings(home)["hooks"]["PreToolUse"]
        self.assertEqual(hooks[0], foreign)
        self.assertEqual(hooks[1]["matcher"], "Bash|Monitor")
        # The deployed hook, run as Claude runs it, names the reason for
        # either tool that runs a shell command.
        for tool in ("Bash", "Monitor"):
            event = {
                "tool_name": tool,
                "tool_input": {"command": "timeout 5 find . -delete"},
                "cwd": str(home),
            }
            output = subprocess.run(
                hooks[1]["hooks"][0]["command"],
                shell=True,
                input=json.dumps(event),
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            with self.subTest(tool=tool):
                self.assertEqual(
                    json.loads(output)["hookSpecificOutput"][
                        "permissionDecisionReason"
                    ],
                    "`find . -delete` is denied by the shell rules: use fd",
                )

        write_permissions(config_root, deny=[["find"]])
        run_sync(config_root=config_root, home=home)
        self.assertEqual(len(claude_settings(home)["hooks"]["PreToolUse"]), 2)

    def test_restructure_reaches_the_claude_hook(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        run_sync(config_root=config_root, home=home)
        sidecar = home / ".claude/shell-unwrap.json"
        # Unset, it is left out.
        self.assertNotIn("policy", json.loads(sidecar.read_text()))

        write_permissions(config_root, allow=[["git", "status"]], restructure="deny")
        run_sync(config_root=config_root, home=home)
        self.assertEqual(
            json.loads(sidecar.read_text())["policy"]["restructure"], "deny"
        )
        (hook,) = claude_settings(home)["hooks"]["PreToolUse"]
        event = {
            "tool_name": "Bash",
            "tool_input": {"command": "$tool status"},
            "cwd": str(home),
        }
        output = subprocess.run(
            hook["hooks"][0]["command"],
            shell=True,
            input=json.dumps(event),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        decision = json.loads(output)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(
            "name the program literally", decision["permissionDecisionReason"]
        )

    def test_prompts_deny_reaches_the_claude_hook_and_opencode_plugin(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]], prompts="deny")
        run_sync(config_root=config_root, home=home)
        for sidecar in (
            home / ".claude/shell-unwrap.json",
            home / ".config/opencode/shell-unwrap.json",
        ):
            self.assertEqual(
                json.loads(sidecar.read_text())["policy"]["prompts"], "deny"
            )
        (hook,) = claude_settings(home)["hooks"]["PreToolUse"]
        event = {
            "tool_name": "Bash",
            "tool_input": {"command": "curl x"},
            "cwd": str(home),
        }
        output = subprocess.run(
            hook["hooks"][0]["command"],
            shell=True,
            input=json.dumps(event),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        decision = json.loads(output)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("no allow rule covers", decision["permissionDecisionReason"])
        self.assertIn("prompts are off", decision["permissionDecisionReason"])

    def test_rule_strings_split_on_whitespace_and_expand_braces(self) -> None:
        config_root, _ = self.new_roots()
        write(config_root / "permissions" / "policy.yaml", "")
        write(
            config_root / "permissions" / "commands" / "rules.yaml",
            "allow:\n"
            "- gh pr {list,\n    view}\n"
            "- exact: '{python,python3} --version'\n"
            "deny:\n"
            "- prefix: gh api\n"
            "  tail: ['{-X,--method} {POST,PUT}', -f]\n"
            "  reason: ask the owner\n"
            "- prefix: wt\n"
            "  text: ' {-y,--yes}'\n",
        )

        commands = load_permissions(config_root / "permissions").commands

        self.assertEqual(
            [describe_rule(rule) for rule in commands.allow],
            [
                "gh pr list",
                "gh pr view",
                "python --version (exact)",
                "python3 --version (exact)",
            ],
        )
        self.assertEqual(
            [(describe_rule(rule), rule.reason) for rule in commands.deny],
            [
                (
                    "gh api +--method POST +--method PUT +-X POST +-X PUT +-f",
                    "ask the owner",
                ),
                ("wt ~ --yes ~ -y", None),
            ],
        )

    def test_permission_target_raw_keys_remain_exact(self) -> None:
        config_root, _ = self.new_roots()
        write(
            config_root / "permissions" / "policy.yaml",
            "targets:\n  opencode:\n    raw:\n      futureNativeKey: true\n",
        )

        permissions = load_permissions(config_root / "permissions")

        self.assertEqual(
            permissions.targets.root["opencode"].raw,
            {"futureNativeKey": True},
        )


class SourceLoweringTests(SyncCase):
    def test_a_rule_needs_no_frontmatter_and_no_global_source(self) -> None:
        config_root, home = self.new_roots()
        write(config_root / "rules" / "plain.md", "Plain body\n")

        run_sync(config_root=config_root, home=home)

        self.assertEqual((home / ".claude/rules/plain.md").read_text(), "Plain body\n")
        self.assertEqual((home / ".codex/AGENTS.md").read_text(), "Plain body\n")

    def test_global_rules_skills_agents_sync(self) -> None:
        config_root, home = self.new_roots()

        write(
            config_root / "global" / "AGENTS.md",
            source_doc("global", "Global body\n", description="Team defaults"),
        )
        write(
            config_root / "rules" / "python.md",
            source_doc(
                "rule",
                "Rule body\n",
                description="Python rules",
                extra={
                    "codex:rules": [
                        {
                            "pattern": ["python"],
                            "decision": "prompt",
                            "justification": "Python scripts need review.",
                        }
                    ],
                },
            ),
        )
        write(
            config_root / "agents" / "reviewer.md",
            source_doc(
                "agent",
                "Agent body\n",
                description="Review code\nacross multiple lines",
                extra={
                    "effort": "high",
                    "color": "blue",
                    "claude:model": "claude-override",
                    "opencode:mode": "subagent",
                    "opencode:permissions": [{"action": "shell", "effect": "ask"}],
                    "opencode:model": "opencode-model",
                    "opencode:color": "#06b6d4",
                    "codex:model": "gpt-5",
                    "codex:nickname_candidates": ["Ada"],
                    "codex:personality": "pragmatic",
                    "codex:service_tier": "flex",
                },
            ),
        )
        write(
            config_root / "commands" / "review-pr.md",
            source_doc(
                "command",
                "Review pull request $ARGUMENTS.\n",
                description="Review a pull request",
                extra={
                    "execution": {"agent": "reviewer", "subtask": True},
                    "claude:model": "opus",
                    "opencode:model": "gpt-5",
                },
            ),
        )
        run_sync(config_root=config_root, home=home)

        generated = {
            ".claude/CLAUDE.md": "Global body\n",
            ".config/opencode/AGENTS.md": "Global body\n",
            ".codex/AGENTS.md": "Global body\n\nRule body\n",
            ".claude/rules/python.md": "Rule body\n",
            ".codex/rules/coding-agents.rules": (
                "# Generated by coding-agents sync\n"
                'prefix_rule(pattern=["python"], decision="prompt", '
                'justification="Python scripts need review.")\n'
            ),
            ".claude/agents/reviewer.md": (
                "---\nname: reviewer\ndescription: 'Review code\n\n"
                "  across multiple lines'\neffort: high\ncolor: blue\n"
                "model: claude-override\n---\n\nAgent body\n"
            ),
            ".config/opencode/agents/reviewer.md": (
                "---\ndescription: 'Review code\n\n  across multiple lines'\n"
                "color: '#06b6d4'\nmodel: opencode-model\nmode: subagent\n"
                "permissions:\n- action: shell\n  resource: '*'\n  effect: ask\n"
                "request:\n  body:\n    reasoningEffort: high\n---\n\nAgent body\n"
            ),
            ".codex/agents/reviewer.toml": (
                'name = "reviewer"\n'
                'description = "Review code\\nacross multiple lines"\n'
                'developer_instructions = "Agent body"\n'
                'model_reasoning_effort = "high"\nmodel = "gpt-5"\n'
                'personality = "pragmatic"\nservice_tier = "flex"\n'
                'nickname_candidates = ["Ada"]\n'
            ),
            ".claude/skills/review-pr/SKILL.md": (
                "---\nname: review-pr\ndescription: Review a pull request\n"
                "agent: reviewer\ncontext: fork\nmodel: opus\n---\n\n"
                "Review pull request $ARGUMENTS.\n"
            ),
            ".config/opencode/commands/review-pr.md": (
                "---\ndescription: Review a pull request\nagent: reviewer\n"
                "subagent: true\nmodel: gpt-5\n---\n\nReview pull request $ARGUMENTS.\n"
            ),
            ".codex/skills/review-pr/SKILL.md": (
                "---\nname: review-pr\ndescription: Review a pull request\n---\n\n"
                "Review pull request $ARGUMENTS.\n"
            ),
            ".codex/skills/review-pr/agents/openai.yaml": (
                "policy:\n  allow_implicit_invocation: false\n"
            ),
        }
        self.assertEqual(
            {path: (home / path).read_text() for path in generated}, generated
        )
        # Codex discovers skills/ and agents/ itself: nothing to register.
        self.assertEqual(existing(home, [".codex/config.toml"]), [])

    def test_target_native_aliases_use_documented_spellings(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "skills" / "native" / "SKILL.md",
            source_doc(
                "skill",
                "Skill body\n",
                extra={
                    "claude": {
                        "disable-model-invocation": True,
                        "allowed-tools": ["Read"],
                    },
                    "codex": {"allowed-tools": ["Bash"]},
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        claude_skill = frontmatter(home / ".claude/skills/native/SKILL.md")
        self.assertIs(claude_skill["disable-model-invocation"], True)
        self.assertEqual(claude_skill["allowed-tools"], ["Read"])
        codex_skill = frontmatter(home / ".agents/skills/native/SKILL.md")
        self.assertNotIn("disable-model-invocation", codex_skill)
        self.assertEqual(codex_skill["allowed-tools"], ["Bash"])

    def test_a_skill_narrowed_by_only_keeps_each_readers_own_directory(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "skills/narrow/SKILL.md",
            source_doc(
                "skill",
                "Body\n",
                description="Narrow",
                extra={"only": ["claude", "codex"]},
            ),
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            {
                directory: (home / directory / "narrow/SKILL.md").exists()
                for directory in (
                    ".agents/skills",
                    ".claude/skills",
                    ".codex/skills",
                    ".config/opencode/skills",
                )
            },
            {
                ".agents/skills": False,
                ".claude/skills": True,
                ".codex/skills": True,
                ".config/opencode/skills": False,
            },
        )

    def test_only_restricts_emission_and_skips_foreign_omits(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "global" / "AGENTS.md",
            source_doc("global", "Shared global\n"),
        )
        write(
            config_root / "rules" / "opencode-shell.md",
            source_doc(
                "rule",
                "OpenCode-only body\n",
                description="OpenCode shell guidance",
                extra={"only": ["opencode"]},
            ),
        )
        write(
            config_root / "commands" / "claude-only.md",
            source_doc(
                "command",
                "Run me\n",
                description="Claude only",
                extra={
                    "only": ["claude"],
                    "claude": {"description": "Claude only"},
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        opencode_rule = home / ".config" / "opencode" / "rules" / "opencode-shell.md"
        self.assertEqual(
            opencode_rule.read_text(encoding="utf-8"), "OpenCode-only body\n"
        )
        self.assertFalse((home / ".claude" / "rules" / "opencode-shell.md").exists())
        self.assertNotIn(
            "OpenCode-only body",
            (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8"),
        )
        self.assertTrue(
            (home / ".claude" / "skills" / "claude-only" / "SKILL.md").exists()
        )
        self.assertFalse(
            (home / ".config" / "opencode" / "commands" / "claude-only.md").exists()
        )

    def test_skill_frontmatter_reaches_each_reader_in_its_own_vocabulary(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "skills" / "s1" / "SKILL.md",
            source_doc(
                "skill",
                "body\n",
                description="skill",
                extra={
                    "paths": ["docs/**"],
                    "disable_model_invocation": True,
                    "license": "MIT",
                    "metadata": {"owner": "platform"},
                    "internal": {"version": "1.2.3", "note": "x"},
                    "opencode:compatibility": "opencode",
                    "claude:when_to_use": "Use when editing docs.",
                    "claude:argument-hint": "[path]",
                    "claude:user-invocable": False,
                    "claude:allowed-tools": ["Read", "Grep"],
                    "claude:disallowed-tools": ["Bash"],
                    "claude:model": "sonnet",
                    "claude:effort": "high",
                    "claude:context": "fork",
                    "claude:agent": "Explore",
                    "claude:shell": "bash",
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        shared = {
            "name": "s1",
            "description": "skill",
            "license": "MIT",
            "metadata": {"owner": "platform"},
            "disable-model-invocation": True,
        }
        self.assertEqual(
            frontmatter(home / ".claude/skills/s1/SKILL.md"),
            {
                **shared,
                "paths": ["docs/**"],
                "when_to_use": "Use when editing docs.",
                "argument-hint": "[path]",
                "user-invocable": False,
                "allowed-tools": ["Read", "Grep"],
                "disallowed-tools": ["Bash"],
                "model": "sonnet",
                "effort": "high",
                "context": "fork",
                "agent": "Explore",
                "shell": "bash",
            },
        )
        self.assertEqual(
            frontmatter(home / ".agents/skills/s1/SKILL.md"),
            {**shared, "compatibility": "opencode"},
        )
        # Codex and OpenCode share one copy; Claude keeps its own.
        self.assertEqual(
            existing(
                home,
                [
                    ".agents/skills/s1",
                    ".claude/skills/s1",
                    ".codex/skills/s1",
                    ".config/opencode/skills/s1",
                ],
            ),
            [".agents/skills/s1", ".claude/skills/s1"],
        )

    def test_codex_explicit_skill_policy_merges_with_openai_metadata(self) -> None:
        rows = (
            (
                "bundled metadata",
                {"disable_model_invocation": True},
                {
                    "skills/explicit/agents/openai.yaml": "interface:\n"
                    "  display_name: Explicit\npolicy:\n"
                    "  allow_implicit_invocation: true\ndependencies:\n  tools: []\n"
                },
                {
                    "interface": {"display_name": "Explicit"},
                    "policy": {"allow_implicit_invocation": False},
                    "dependencies": {"tools": []},
                },
            ),
            (
                "native metadata",
                {
                    "disable_model_invocation": True,
                    "codex:openai": {
                        "policy": {"products": ["codex"]},
                        "dependencies": {
                            "tools": [{"value": "docs", "command": "docs-mcp"}]
                        },
                    },
                },
                {},
                {
                    "policy": {
                        "allow_implicit_invocation": False,
                        "products": ["codex"],
                    },
                    "dependencies": {
                        "tools": [
                            {"type": "mcp", "value": "docs", "command": "docs-mcp"}
                        ]
                    },
                },
            ),
        )
        for name, extra, bundled, expected in rows:
            with self.subTest(name):
                config_root, home = self.new_roots()
                write(
                    config_root / "skills/explicit/SKILL.md",
                    source_doc(
                        "skill", "Body\n", description="Explicit only", extra=extra
                    ),
                )
                write_files(config_root, bundled)

                run_sync(config_root=config_root, home=home)

                skill = home / ".agents/skills/explicit"
                self.assertEqual(
                    safe_load_yaml((skill / "agents/openai.yaml").read_text()),
                    expected,
                )
                self.assertIn(
                    "disable-model-invocation: true", (skill / "SKILL.md").read_text()
                )

    def test_bundled_skill_scripts_keep_owner_execute_bit(self) -> None:
        config_root, home = self.new_roots()
        runner_skill(config_root)

        run_sync(config_root=config_root, home=home)

        roots = (home / ".claude/skills/runner", home / ".agents/skills/runner")
        for root in roots:
            with self.subTest(root=root):
                script = root / "scripts/poll.sh"
                self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o700)
                notes = root / "references/notes.md"
                self.assertEqual(stat.S_IMODE(notes.stat().st_mode), 0o600)

        # Content is unchanged, so this only passes if the writer reconciles
        # mode independently of the content-equality short circuit.
        deployed = roots[0] / "scripts/poll.sh"
        deployed.chmod(0o600)
        run_sync(config_root=config_root, home=home)

        self.assertEqual(stat.S_IMODE(deployed.stat().st_mode), 0o700)

    def test_bundled_skill_scripts_are_allowed_wherever_a_copy_lives(
        self,
    ) -> None:
        config_root, home = self.new_roots()
        runner_skill(config_root)
        write_permissions(config_root, allow=[["git", "status"]])

        run_sync(config_root=config_root, home=home)

        script = "skills/runner/scripts/poll.sh"
        judged = shell_unwrap_judgments(
            home,
            [
                # Where OpenCode deploys the skill, the shared skills directory
                # that holds the same files, and the canonical source, in each
                # spelling of a path below the home directory.
                f"~/.config/opencode/{script}",
                f"~/.agents/{script}",
                f"$HOME/.agents/{script}",
                f"{home.as_posix()}/.agents/{script}",
                f"{config_root.as_posix()}/{script}",
                # Only executables.
                "~/.agents/skills/runner/notes.md",
            ],
        )

        self.assertEqual(
            [verdict["decision"] for verdict in judged.values()],
            ["allow"] * 5 + ["ask"],
        )
        # Codex's PermissionRequest hook lets the script leave the sandbox.
        config = tomllib.loads((home / ".codex/config.toml").read_text())
        (request,) = config["hooks"]["PermissionRequest"]
        event = {"tool_name": "Bash", "tool_input": {"command": f"~/.agents/{script}"}}
        answer = subprocess.run(
            request["hooks"][0]["command"],
            shell=True,
            input=json.dumps(event),
            env={**os.environ, "HOME": str(home)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertIn('"behavior":"allow"', answer)

    def test_claude_and_opencode_agents_keep_their_native_fields(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "agents" / "reviewer.md",
            source_doc(
                "agent",
                "body\n",
                description="Reviewer agent",
                extra={
                    "claude": {
                        "permissionMode": "acceptEdits",
                        "memory": "project",
                        "isolation": "worktree",
                        "mcpServers": ["docs"],
                        "autoCompactWindow": 100000,
                        "omitClaudeMd": True,
                        "observer": "watcher",
                        "tools": ["Read", "mcp__github", "mcp__jaeger__*"],
                        "disallowedTools": ["mcp__*", "Edit"],
                    },
                    "effort": "high",
                    "opencode:mode": "subagent",
                    "opencode:request": {"body": {"temperature": 0.1}},
                    "opencode:steps": 5,
                    "opencode:hidden": True,
                    "opencode:disabled": False,
                    "opencode:permissions": [
                        {"action": "shell", "effect": "ask"},
                        {"action": "shell", "resource": "git diff*", "effect": "allow"},
                        {"action": "subagent", "effect": "deny"},
                    ],
                },
            ),
        )
        write(
            config_root / "agents" / "denylist.md",
            source_doc(
                "agent",
                "body\n",
                description="Denylist agent",
                extra={"claude": {"disallowedTools": ["Edit", "Write"]}},
            ),
        )
        write(
            config_root / "agents" / "second.md",
            source_doc(
                "agent",
                "body\n",
                description="Second agent",
                extra={
                    "opencode": {
                        "mode": "subagent",
                        "permissions": [{"action": "edit", "effect": "deny"}],
                        # Left unvalidated: the request body is the provider's,
                        # and ReasoningEffort is an open set.
                        "request": {"body": {"reasoningEffort": "model-specific"}},
                    },
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        claude = frontmatter(home / ".claude/agents/reviewer.md")
        self.assertEqual(
            {key: value for key, value in claude.items() if key != "effort"},
            {
                "name": "reviewer",
                "description": "Reviewer agent",
                "tools": ["Read", "mcp__github", "mcp__jaeger__*"],
                "disallowedTools": ["mcp__*", "Edit"],
                "permissionMode": "acceptEdits",
                "isolation": "worktree",
                "memory": "project",
                "mcpServers": ["docs"],
                "autoCompactWindow": 100000,
                "omitClaudeMd": True,
                "observer": "watcher",
            },
        )
        self.assertEqual(
            frontmatter(home / ".claude/agents/denylist.md"),
            {
                "name": "denylist",
                "description": "Denylist agent",
                "disallowedTools": ["Edit", "Write"],
            },
        )
        # Only native ConfigAgent.Info keys, so OpenCode skips its v1 migration;
        # the id comes from the file name.
        self.assertEqual(
            frontmatter(home / ".config/opencode/agents/reviewer.md"),
            {
                "description": "Reviewer agent",
                "request": {"body": {"reasoningEffort": "high", "temperature": 0.1}},
                "mode": "subagent",
                "hidden": True,
                "steps": 5,
                "disabled": False,
                "permissions": [
                    {"action": "shell", "resource": "*", "effect": "ask"},
                    {"action": "shell", "resource": "git diff*", "effect": "allow"},
                    {"action": "subagent", "resource": "*", "effect": "deny"},
                ],
            },
        )
        self.assertEqual(
            frontmatter(home / ".config/opencode/agents/second.md"),
            {
                "description": "Second agent",
                "request": {"body": {"reasoningEffort": "model-specific"}},
                "mode": "subagent",
                "permissions": [{"action": "edit", "resource": "*", "effect": "deny"}],
            },
        )

    def test_opencode_takes_a_portable_color_as_hex(self) -> None:
        """OpenCode 2 accepts only hex, so a Claude color name maps to one and
        a native hex override still wins."""
        for override, expected in ((None, "#3b82f6"), ("#ff5733", "#ff5733")):
            with self.subTest(override=override):
                config_root, home = self.new_roots()
                write_files(
                    config_root,
                    agent_file(
                        {
                            "color": "blue",
                            **({"opencode": {"color": override}} if override else {}),
                        }
                    ),
                )

                run_sync(config_root=config_root, home=home)

                opencode = frontmatter(home / ".config/opencode/agents/reviewer.md")
                self.assertEqual(opencode["color"], expected)
                self.assertEqual(
                    frontmatter(home / ".claude/agents/reviewer.md")["color"], "blue"
                )

    def test_opencode_command_target_fields_override_execution(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "commands" / "review.md",
            source_doc(
                "command",
                "Review $ARGUMENTS and @src/file.py.\n",
                description="Portable description",
                extra={
                    "execution": {"agent": "reviewer", "subtask": False},
                    "opencode:description": "OpenCode description",
                    "opencode:agent": "explore",
                    "opencode:subagent": True,
                    "opencode:model": "opencode/model",
                },
            ),
        )

        run_sync(config_root=config_root, home=home)

        opencode_command = (
            home / ".config" / "opencode" / "commands" / "review.md"
        ).read_text(encoding="utf-8")
        self.assertIn("description: OpenCode description", opencode_command)
        self.assertIn("agent: explore", opencode_command)
        self.assertIn("subagent: true", opencode_command)
        self.assertIn("model: opencode/model", opencode_command)
        self.assertIn("Review $ARGUMENTS and @src/file.py.", opencode_command)

    def test_codex_config_preserves_existing_content(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "skills" / "s1" / "SKILL.md",
            source_doc("skill", "body\n", description="skill"),
        )
        write(
            config_root / "agents" / "reviewer.md",
            source_doc("agent", "body\n", description="Review code"),
        )
        config = 'model = "gpt-5.4"\napproval_policy = "on-request"\n'
        write(home / ".codex" / "config.toml", config)

        run_sync(config_root=config_root, home=home)

        self.assertEqual((home / ".codex" / "config.toml").read_text(), config)


class NativePreservationTests(SyncCase):
    def test_unpatched_json_settings_are_preserved(self) -> None:
        config_root, home = self.new_roots()
        write(
            home / ".claude" / "settings.json",
            json.dumps(
                {
                    "permissions": {
                        "allow": ["Read"],
                        "deny": ["Write"],
                    },
                    "model": "opus",
                }
            ),
        )
        write(
            config_root / "target-config" / "claude" / "settings.json",
            json.dumps(
                {
                    "permissions": {"allow": ["Read", "Grep"]},
                    "statusLine": {"type": "command", "command": "echo ok"},
                }
            ),
        )

        run_sync(config_root=config_root, home=home)

        claude = claude_settings(home)
        self.assertEqual(claude["permissions"]["allow"], ["Read"])
        self.assertEqual(claude["permissions"]["deny"], ["Write"])
        self.assertEqual(claude["model"], "opus")
        self.assertNotIn("statusLine", claude)


def pi_file_judgments(
    home: Path, expected: dict[tuple[str, bool], str]
) -> dict[tuple[str, bool], str]:
    """The `(path, write)` accesses the installed Pi binary judges otherwise
    than `expected`, each with its decision, from a project directory in
    `home`."""
    binary = home / ".pi/agent/extensions/shell-unwrap" / UNWRAP_NAME
    project = home / "project"
    project.mkdir(exist_ok=True)
    wrong = {}
    for (path, write_), decision in expected.items():
        request = {"files": [{"path": path, "write": write_}], "cwd": str(project)}
        verdict = json.loads(
            subprocess.run(
                [str(binary), "judge"],
                input=json.dumps(request),
                # The home the rules were compiled for.
                env={**os.environ, "HOME": str(home)},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        if verdict["decision"] != decision:
            wrong[path, write_] = verdict["decision"]
    return wrong


class PiTargetTests(SyncCase):
    def pi_permissions(self, home: Path) -> Any:
        return load_json(home / ".pi/agent/extensions/pi-permission-system/config.json")

    def test_the_extension_decides_file_tools_and_the_package_only_mcp(self) -> None:
        """shell-unwrap's extension decides shell commands and the file tools
        by Claude's permission set, where `write` folds onto `edit`; the
        permission package carries the MCP tool decision alone."""
        config_root, home = self.new_roots()
        write_permissions(
            config_root,
            allow=[["git", "status"]],
            ask=[["rmdir"]],
            deny=[{"prefix": "git push", "tail": ["--force"], "reason": "lease it"}],
            wrappers=["env", "command"],
            secret_names=["EXAMPLE_TOKEN"],
            secret_paths=["**/.env"],
            tools={"read": "allow", "edit": "allow", "write": "ask"},
            workspace={"allow": ["~/Developer"], "deny": ["~/.ssh"]},
        )
        write(config_root / "skills" / "shared" / "SKILL.md", "---\n---\nbody\n")
        write(
            config_root / "mcp" / "browser.yaml",
            "command: browser-mcp\ndescription: A browser.\ntools:\n  click: ask\n",
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            pi_file_judgments(
                home,
                {
                    ("notes.txt", False): "allow",
                    ("notes.txt", True): "ask",
                    ("nested/.env", False): "deny",
                    ("~/.ssh/id_ed25519", False): "deny",
                    ("~/Developer/repo/a.py", False): "allow",
                    ("/etc/hosts", False): "ask",
                    # What Pi itself reads with the `read` tool.
                    ("~/.agents/skills/shared/SKILL.md", False): "allow",
                    ("~/.pi/agent/skills/local/SKILL.md", False): "allow",
                    ("~/.pi/agent/auth.json", False): "ask",
                },
            ),
            {},
        )
        self.assertEqual(
            self.pi_permissions(home),
            {
                "permission": {
                    "*": "allow",
                    "bash": {"*": "allow"},
                    "external_directory": "allow",
                    "mcp": {"browser:click": "ask"},
                }
            },
        )
        self.assertEqual(
            load_json(home / ".pi/agent/mcp.json")["mcpServers"]["browser"],
            {"command": "browser-mcp", "description": "A browser."},
        )
        self.assertEqual(
            load_json(home / ".pi/agent/settings.json")["packages"],
            ["npm:@gotgenes/pi-permission-system@46.1.0"],
        )

    def test_permission_system_installs_only_when_something_needs_it(self) -> None:
        """An agent deny alone installs it, with a permissive base so the
        extension's ask default changes nothing else."""
        config_root, home = self.new_roots()
        write(config_root / "global" / "AGENTS.md", "Global\n")
        write(config_root / "rules" / "style.md", "Rule\n")

        run_sync(config_root=config_root, home=home)

        self.assertEqual((home / ".pi/agent/AGENTS.md").read_text(), "Global\n\nRule\n")
        self.assertFalse((home / ".pi/agent/settings.json").exists())

        write(
            config_root / "agents" / "reader.md",
            source_doc("agent", "Read\n", extra={"deny": ["shell"]}),
        )
        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            self.pi_permissions(home)["permission"],
            {"*": "allow", "bash": {"*": "allow"}, "external_directory": "allow"},
        )
        self.assertEqual(
            load_json(home / ".pi/agent/settings.json")["packages"],
            [
                "npm:@gotgenes/pi-permission-system@46.1.0",
                "npm:@gotgenes/pi-subagents@26.0.2",
            ],
        )

    def test_a_patch_cannot_write_command_policy(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        write(
            config_root / "patches" / "pi-permissions.yaml",
            "set:\n  /permission/bash/rm *: allow\n",
        )

        with self.assertRaisesRegex(PatchError, "cannot touch /permission/bash"):
            run_sync(config_root=config_root, home=home)

    def test_patches_install_and_configure_autoformat(self) -> None:
        config_root, home = self.new_roots()
        write_permissions(config_root, allow=[["git", "status"]])
        write(
            config_root / "patches" / "pi-settings.yaml",
            "extend:\n  /packages: ['npm:@gotgenes/pi-autoformat@5.1.11']\n",
        )
        write(
            config_root / "patches" / "pi-autoformat.yaml",
            "replace:\n  /chains: {.toml: [{fallback: [taplo]}]}\n",
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            load_json(home / ".pi/agent/settings.json")["packages"],
            ["npm:@gotgenes/pi-autoformat@5.1.11"],
        )
        self.assertEqual(
            load_json(home / ".pi/agent/extensions/pi-autoformat/config.json"),
            {"chains": {".toml": [{"fallback": ["taplo"]}]}},
        )

    def test_a_command_becomes_a_prompt_template(self) -> None:
        config_root, home = self.new_roots()
        write(
            config_root / "commands" / "review.md",
            source_doc(
                "command",
                "Review $ARGUMENTS\n",
                description="Review a change",
                extra={"pi:argument-hint": "[focus]"},
            ),
        )

        run_sync(config_root=config_root, home=home)

        self.assertEqual(
            (home / ".pi/agent/prompts/review.md").read_text(),
            "---\ndescription: Review a change\nargument-hint: '[focus]'\n---\n\n"
            "Review $ARGUMENTS\n",
        )


if __name__ == "__main__":
    unittest.main()
