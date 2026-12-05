# Pi Target Reference

The compiler targets the latest Pi release (`@earendil-works/pi-coding-agent`)
and writes below `<home>/.pi/agent`. Pi has no permission system and no named
agents of its own. shell-unwrap's extension decides shell commands and the
file tools. For the rest the compiler installs two Pi packages and writes the
configuration they read. It pins both, because each lowering below was checked
against that version:

| Package | Carries | Installed when |
| --- | --- | --- |
| `@gotgenes/pi-permission-system@46.1.0` | MCP tool decisions; an agent's `deny` and native `permission` | an MCP server has `tools`, or an agent has either field |
| `@gotgenes/pi-subagents@26.0.2` | named agents | an agent exists |

## Generated surfaces

| Source | Output |
| --- | --- |
| Global and rules | `<home>/.pi/agent/AGENTS.md`, the global body followed by each rule |
| Skill | `<home>/.agents/skills/<directory>/`, shared with Codex and OpenCode; `<home>/.pi/agent/skills/<directory>/` when `only` leaves out a shared reader |
| Command | `<home>/.pi/agent/prompts/<source-file>.md`, a prompt template |
| Agent | `<home>/.pi/agent/agents/<source-file>.md` |
| MCP server | owned `mcpServers/<id>` fields in `<home>/.pi/agent/mcp.json` |
| Permissions | `<home>/.pi/agent/extensions/shell-unwrap/`: the extension, its binary, and `shell-unwrap.json`; MCP tool decisions as the owned `permission/mcp` map in `<home>/.pi/agent/extensions/pi-permission-system/config.json` |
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

shell-unwrap's extension decides every `bash` call and every call of a
built-in file tool. It lands in `extensions/shell-unwrap/`, where Pi discovers
its `index.js`, beside the binary and a `shell-unwrap.json` that holds the
command rules as the source writes them, the policy, and Claude's permission
set (`claude.permission_values`). The three are installed whenever permissions
exist. On each call the extension asks the binary's `judge` and acts on the
answer:

| Decision | Result |
| --- | --- |
| allow | the call runs |
| deny | the call is blocked with the rule's reason |
| ask | the user chooses "Yes", "Yes, for this session", or "No"; a session approval covers that exact call |

Without a UI, an ask blocks. The extension blocks the call when the binary
cannot run, so the guards fail closed. If the extension itself fails to load,
nothing is gated.

A file tool is judged by the Read and Edit rules of Claude's permission set,
so the portable fields mean what they mean on Claude:

| Tool | Judged as |
| --- | --- |
| `read`, `grep`, `find`, `ls` | a read of the path it names, or of the working directory when it names none |
| `edit`, `write` | an edit of the path it names; Claude's Edit rules cover every tool that writes, so `write` folds onto `edit` with the stricter decision |

A read is allowed in the working directory and in each literal
`workspace.allow` directory. Pi reads its skills and packages with the `read`
tool, so the compiler also allows reads below `skills/` and `npm/` of
`<home>/.pi/agent`, and below `~/.agents/skills` when it writes shared skills.
Any other path asks.

The permission system is installed only for what the extension cannot see,
which agent calls a tool and MCP tools. Its map then holds `*: allow`,
`bash: {"*": "allow"}` and `external_directory: allow`, so it decides nothing
the extension decides, plus `mcp` with each `<server>:<tool>` decision. A
config the permission system cannot find asks for everything, so the three
allows are always written with it. An agent's `shell` deny lowers to
`bash: deny` in its own `permission:` map.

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
