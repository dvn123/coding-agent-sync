# Antigravity Target Reference

## Generated surfaces

| Source | Output |
| --- | --- |
| Global | `<home>/.gemini/config/AGENTS.md` |
| Rule | `<home>/.gemini/config/rules/<stem>.md` |
| Skill | `<home>/.gemini/config/skills/<directory>/` |
| Command | `<home>/.gemini/config/skills/<stem>/SKILL.md` |
| Agent | `<home>/.gemini/config/agents/<file>.md` |
| MCP server | owned pointers in `<home>/.gemini/config/mcp_config.json` |
| Permissions | shell-unwrap's hook in `<home>/.gemini/config/hooks.json`, with `hooks/shell-unwrap` and its rules beside it; `agentMode` and `permissions` in `<home>/.gemini/antigravity-cli/settings.json` |

The Antigravity App (2.x) and CLI (`agy`) read the same personal root,
`<home>/.gemini/config/`, so one target serves both. Antigravity does not read
`<home>/.agents/skills`, so each skill gets its own copy. No source takes
Antigravity native fields; raw files come from
`target-config/antigravity/raw/`, except `mcp_config.json`, `hooks.json`, and
`config.json`.

`capabilities/targets/test_antigravity_loading.py` and
`test_antigravity_permissions.py` in the `coding-agent-capabilities` project check the output with the signed-in `agy`.
They copy the compiled tree into a throwaway repository's `.agents/`, which
has the same layout, pass the compiled CLI settings through `--settings`,
which `agy` never saves, and ask the agent what it loaded and what it may
run. Print mode cannot prompt: an action that would ask is refused and listed
in `denied_actions`.

## Instructions, rules, and skills

The global source becomes `AGENTS.md`, which takes no frontmatter. Each rule
is written with `trigger: always_on` and its description; without a valid
`trigger`, Antigravity drops a rule silently. Antigravity truncates a rule
file over 24,000 bytes.

Skill frontmatter is `name`, `description`, `disable-model-invocation`, and
`metadata`. A command becomes a skill with `disable-model-invocation: true`,
which the user runs as `/<stem>`. Skills have no delegated execution, so
`execution.agent` or `execution.subtask` needs `omit: [execution]`
(`antigravity.skill-execution`).

## Agents

An agent without `tools` gets a small read-only set, so each agent names the
harness tools `read_file`, `edit_file`, `write_file`, `run_command`,
`manage_task`, `search_web`, and `invoke_subagent`, less those its `deny`
removes:

| `deny` | Removed tools |
| --- | --- |
| `shell` | `run_command`, `manage_task` |
| `edit` | `edit_file`, `write_file` |
| `webfetch`, `websearch` | `search_web` |
| `delegate` | `invoke_subagent` |

A misspelled tool name hangs the subagent; `antigravity.agent-tools` runs an
agent with a shell and one without. Each agent is a subagent only
(`subagent: true`, `mainAgent: false`) and inherits the session's model. Agent
files have no effort field, so `effort` needs `omit: [effort]`
(`antigravity.agent-effort`). Subagents always run asynchronously, so
`background` needs nothing; `color` is dropped.

## MCP servers

Each server keeps `command`, `args`, and `env`, or `url`. `enabled: false`
becomes `disabled: true`, and a tool decided `deny` lands in `disabledTools`,
which hides it from the agent. An `allow` or `ask` becomes
`mcp(<id>/<tool>)` in the CLI's rules; an undecided tool asks. Antigravity
creates `mcp_config.json` empty, which the writer reads as an empty object.

## Permissions

Antigravity resolves deny over ask over allow, as Claude does, and a
`PreToolUse` hook can approve, ask, or deny a tool call. So the command and
file policy is shell-unwrap's hook, registered as `coding-agents` in
`hooks.json` for `run_command`, `search_web`, and the file tools. The CLI loads it
(`antigravity.command-policy`); the App reads the same root, but no probe
drives the App. It reads the command rules as the source writes them, the
policy, and Claude's permission set for its path rules from
`hooks/shell-unwrap.json` (`claude.unwrap_policy_file`) and answers as
Claude's hook does: an allow as `auto_approve`, which still yields to the
user's own deny and ask rules, an ask as `force_ask`, which prompts past an
allow rule or an "always allow" grant, and a deny with its reason. A command
or path no rule decides gets `ask`, which an "always allow" grant still
passes. A hook that fails blocks the call. No native `command(...)` rule is
written.

The hook decides a call of the CLI's `read_file`, `write_file`, or
`edit_file`, and of the App's `view_file`, `list_dir`, `find_by_name`,
`grep_search`, `write_to_file`, `replace_file_content`, or
`multi_replace_file_content`, by the path its argument names, with the Read
and Edit rules Claude gets. `test_antigravity_permissions.py` drives the
CLI's three; the App's names and arguments come from Antigravity's hooks
reference, and no probe drives them. They hold globs, which Antigravity's own file rules do
not: a rule's target there is an exact path or a directory covering what is
below it. An undecided `read` or `edit` counts as `allow`.

The CLI settings carry the rest; the App keeps its own preset:

| Source | Where it lands |
| --- | --- |
| `unmatched` | `agentMode: ""`, Default mode: Auto lets a reviewer model approve commands, and `accept-edits` approves an edit past an ask rule. The hook asks for a command no rule allows; `sandbox` asks too, as on a target without a sandbox, and `allow` reaches the hook as `unmatched` in its command rules |
| `tools.read`, `edit`, `write` | the hook's path rules; a deny is also `read_file(*)` or `write_file(*)`. `edit` and `write` fold onto one decision, the stricter side winning |
| `tools.webfetch` | `read_url(*)` with the decision |
| `tools.websearch` | the hook, which denies a `search_web` call or asks before it: Antigravity has no permission action for web search |
| `workspace.allow`, `ask`, `edit_ask` | the hook's path rules |
| `workspace.deny`, `secret_paths` | the hook's path rules; an exact path or a directory is also a `read_file(<path>)` deny, which denies writing too, for a tool the hook does not know |
| `secret_names` | the hook's deny rules |

Antigravity also lets the agent write in the temp directory (`$TMPDIR`)
unasked, past an ask rule there.

`toolPermission` stays the user's. Its `always-proceed` approves every action
no rule denies, asks included, while deny rules and the hook's denies still
hold; the probes pin `request-review`, the default, through `--settings`.

## Patches

`antigravity-cli-settings` patches the CLI's `settings.json` around the
generated `agentMode` and `permissions`, `antigravity-mcp` patches
`mcp_config.json`, `antigravity-hooks` adds hooks beside `coding-agents`, and
`antigravity-app` patches the App's `config.json`, where the compiler writes
nothing of its own. The App's permission preset lives there:
`userSettings/permissionPreset` (`AGENT_PERMISSION_PRESET_TURBO`, `_AUTO`,
`_DEFAULT`, `_REQUEST_REVIEW`) beside `autoExecutionPolicy` and
`nonWorkspaceFileAccessPolicy`, which the App sets with the preset. A
setting changed in the App or `/config` after the patch wrote it is refused
by the next sync until the patch agrees.

## Not managed

- The App's grants, `userSettings/globalPermissionGrants` in `config.json`,
  which the CLI also reads as a shared scope. Their format is undocumented, so
  the compiler lowers no rule there.
- Plugins. Agent Guard has no Antigravity adapter.
