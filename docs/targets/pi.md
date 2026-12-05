# Pi Target Reference

The compiler targets the latest Pi release (`@earendil-works/pi-coding-agent`)
and writes below `<home>/.pi/agent`. Pi has no permission system and no named
agents of its own, so the compiler installs two Pi packages and writes the
configuration they read. It pins both, because each lowering below was checked
against that version:

| Package | Carries |
| --- | --- |
| `@gotgenes/pi-permission-system@46.1.0` | tool, directory, secret-path, and MCP decisions; agent `deny` |
| `@gotgenes/pi-subagents@26.0.2` | named agents |

## Generated surfaces

| Source | Output |
| --- | --- |
| Global and rules | `<home>/.pi/agent/AGENTS.md`, the global body followed by each rule |
| Skill | `<home>/.agents/skills/<directory>/`, shared with Codex and OpenCode; `<home>/.pi/agent/skills/<directory>/` when `only` leaves out a shared reader |
| Command | `<home>/.pi/agent/prompts/<source-file>.md`, a prompt template |
| Agent | `<home>/.pi/agent/agents/<source-file>.md` |
| MCP server | owned `mcpServers/<id>` fields in `<home>/.pi/agent/mcp.json` |
| Permissions | owned `permission/<surface>` maps in `<home>/.pi/agent/extensions/pi-permission-system/config.json` |
| Packages | owned entries of `packages` in `<home>/.pi/agent/settings.json` |

Pi reads one context file per directory and has no rules directory, so rules
join the global instructions, as on Codex. Rules have no Pi-native fields.
Typed skills use `name`, `description`, `license`, `metadata`, and
`compatibility`; portable `disable_model_invocation` lowers to
`disable-model-invocation: true`. Commands use `description` and
`argument-hint`. A prompt template expands into the current session, so a
command's `execution` needs `omit` (`pi.prompt-execution`). Pi serves skills as
`/skill:<name>`, so a command may share a skill's name.

## Agents

Agents follow the `@gotgenes/pi-subagents` file format. Typed native fields are
`description`, `display_name`, `tools`, `model` (`provider/modelId` or a fuzzy
name), `thinking` (`off` through `max`), `max_turns`, `prompt_mode` (`append`
or `replace`), `inherit_context`, `run_in_background`, `enabled`, `locked`, and
the permission system's `permission` map. Portable `effort` lands as
`thinking`, `background` as `run_in_background: true`; `color` is dropped.

A child receives only the tools its file names, and no extension tool unless
named. An agent without native `tools` therefore names Pi's built-ins,
`codemode`, `tool_search`, and `mcp__*`, which is what an agent inherits on the
other targets. A native `tools` list replaces it.

`deny` lowers to `permission:` entries the permission system enforces per
child: `shell` to `bash: deny`, `edit` to `edit: deny` and `write: deny`. Pi
has no built-in web tool and the allowlist above admits no extension tool, and
the subagents package strips its own tools from every child, so `webfetch`,
`websearch`, and `delegate` need no entry. The permission system reads agent
frontmatter with a line parser that keeps only the `permission` block.

Named agents resolve `model_policy` before rendering. A profile with a model
emits `model` and its effort as `thinking`; one without emits neither, so the
child inherits the parent's model and thinking level.

## Permissions

The permission map's surfaces apply last-match-wins within each map, and the
most restrictive decision across surfaces wins:

| Surface | Contents |
| --- | --- |
| `*` | `allow`, Pi's own default, for every tool no portable field decides |
| `bash` | always `{"*": "allow"}`; shell-unwrap's extension decides every `bash` call |
| `read`, `grep`, `find`, `ls` | the portable `read` decision |
| `edit`, `write` | the portable `edit` and `write` decisions, each on its own gate; with `workspace.edit_ask`, a map of that decision as `*` and an ask for each directory's `/*` |
| `path` | `*: allow`, then every secret path and denied workspace directory as a deny; it gates every file tool and every path a command names |
| `external_directory` | `*` with `workspace.unmatched`, then each workspace root and its `/*` |
| `mcp` | `<server>:<tool>` with each MCP tool decision |

Shell commands are not the permission system's to decide: its `bash` map allows
every call, because it matches a command's text and misses a wrapped, quoted,
or looped command. shell-unwrap's extension decides every `bash` call. It lands
in `extensions/shell-unwrap/`, where Pi discovers its `index.js`, beside the
binary and a `shell-unwrap.json` that holds the command rules as the source
writes them, the policy, and Claude's permission set for its path rules
(`claude.unwrap_policy_file`). The extension, the
binary, and the rules are installed whenever permissions exist. On each `bash`
call the extension asks the binary's `judge` and acts on the answer:

| Decision | Result |
| --- | --- |
| allow | the command runs |
| deny | the call is blocked with the rule's reason |
| ask | the user chooses "Yes", "Yes, for this session", or "No"; a session approval covers that exact command |

Without a UI, an ask blocks. The extension blocks the call when the binary
cannot run, so the guards fail closed. If the extension itself fails to load,
Pi's `bash` is not gated, since the permission system allows it; the other
surfaces (tools, paths, directories, MCP) are unaffected. An agent's `shell`
deny still lowers to `bash: deny` in its own `permission:` map.

Without a permission source, an MCP tool decision or an agent `deny` still
installs the permission system, with `*: allow` and `bash: {"*": "allow"}`,
because a config the permission system cannot find asks for everything. The system
auto-allows reads below Pi's own directories only, so the compiler adds
`~/.agents/skills` to `piInfrastructureReadPaths` when it writes shared skills.
Pi has no built-in web tool, so a `webfetch` or `websearch` decision other than
`allow` needs `omit: [tools]` (`pi.web-tools`).

## MCP

Servers land in Pi's `mcpServers` shape: `command`, `args`, and `env` for a
local server, `url` for a remote one, plus the source `description`, which Pi
lists the server under and ranks its tools by. The compiler leaves `exposure`
at Pi's default, `codemode`; a `pi-mcp` patch may set it per server.

## Patches and raw files

| Patch name | Native file |
| --- | --- |
| `pi-settings` | `<home>/.pi/agent/settings.json` |
| `pi-mcp` | `<home>/.pi/agent/mcp.json` |
| `pi-permissions` | `<home>/.pi/agent/extensions/pi-permission-system/config.json` |
| `pi-autoformat` | `<home>/.pi/agent/extensions/pi-autoformat/config.json` |

Pi writes `settings.json` and `mcp.json` itself, and the permission system
writes its runtime switches into its config, so the compiler owns pointers, not
files. A `pi-permissions` patch may set runtime switches such as
`promptNotifications` and other surfaces, but never `/permission/bash`, since
command policy has one writer. The compiler generates nothing for
`pi-autoformat`: a `pi-settings` patch that extends `/packages` installs the
package, and the `pi-autoformat` patch configures its formatters. Raw files
below `target-config/pi/raw/` mirror below `<home>/.pi/agent`; the four patch
surfaces are reserved.

## Updating the packages

Bump `PERMISSION_PACKAGE` or `SUBAGENTS_PACKAGE` in `targets/pi.py` to a
release at least three days old, read its changelog for changes to the config
or agent format, and run the `pi` live cases. Pi installs a pinned package on
its next start.

Generated files use portable manifests; generated native values use pointer
plus semantic-hash ownership in `config_root/.coding-agents-native.json`.
