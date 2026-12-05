# OpenCode Target Reference

The compiler targets the latest OpenCode 2 release only. OpenCode migrates a
v1-shaped config on every load; the compiler emits native v2 shapes wherever
it has moved to one, and the rest still passes through that migration.

## Generated surfaces

| Source | Output |
| --- | --- |
| Global | `<home>/.config/opencode/AGENTS.md` |
| Rule | `<home>/.config/opencode/rules/<stem>.md`, loaded by an owned `instructions` glob in `opencode.json` |
| Skill | `<home>/.agents/skills/<directory>/`, shared with Codex and Pi; `<home>/.config/opencode/skills/<directory>/` when `only` leaves out Codex, Pi, or OpenCode |
| Command | `<home>/.config/opencode/commands/<source-file>.md` |
| Agent | `<home>/.config/opencode/agents/<source-file>.md` |
| Permissions | owned native `/permissions` rule list in `opencode.json` |
| Permissions | `<home>/.config/opencode/plugins/shell-unwrap.js`, the bundled plugin that decides every shell command, read, and edit, `<home>/.config/opencode/shell-unwrap`, the binary it asks, and `<home>/.config/opencode/shell-unwrap.json`, the rules beside it |

The compiler owns only its glob in `instructions`; other entries, hand-written
or added with a patch `extend`, sit beside it. Rules have no
OpenCode-native fields. Typed skills use
`name`, `description`, `license`, `metadata`, and `compatibility`; commands use
`name`, `description`, `agent`, `subagent`, and `model`; agents use the native
`ConfigAgent.Info` fields `description`, `model` (`provider/model#variant`),
`request`, `mode`, `hidden`, `color` (hex), `steps`, `disabled`, and a
`permissions` rule list, since any other key sends the file through OpenCode's
v1 migration. Effort and sampling go in `request.body`, where the portable
effort also lands. Unknown fields are errors. Portable
`disable_model_invocation` lowers to `disable-model-invocation: true`, which
keeps the skill out of the model's skill list; the skill tool still loads it
when named, so the `opencode.skills` probe pins only the list.
Accepted raw frontmatter is visibly unvalidated and cannot shadow typed or
canonical output.

Permissions land as one ordered `/permissions` list of `{action, resource,
effect}` rules. OpenCode appends it after every agent's built-in rules and
applies the last match. The `shell`, `read`, and `edit` actions each have the
one rule `* ask`. The `edit` action also gates the write and patch tools. A
patch may not touch the V1 `/permission` map, which
OpenCode applies ahead of the native list, and may extend `/permissions` with
any rule except one whose action matches `shell`, since command policy has one
writer.

Named agents resolve `model_policy` before rendering. A profile with a model
emits it and its `reasoningEffort`; one without emits neither, so the agent
inherits the invoking primary agent's model and effort.

OpenCode matches a shell rule against a command node's raw text, so no rule
list can cover `timeout 30 rm`, `FOO=1 rm`, or `/bin/rm`. The compiler writes
no other shell rule than `shell * ask` and installs shell-unwrap's OpenCode
plugin (<https://github.com/dvn123/shell-unwrap>, `dist/opencode/shell-unwrap.js`
in its checkout) whenever it emits permissions. The plugin hooks
`permission.evaluate` and answers every shell evaluation with the binary's
decision for the commands OpenCode found: allow, ask, or deny with the rule's
reason. The binary sits at `<home>/.config/opencode/shell-unwrap`, one
directory above the plugin, beside `shell-unwrap.json`, which holds the
command rules as the source writes them, the policy, and Claude's permission
set for its path rules (`claude.unwrap_policy_file`). OpenCode's own deny, such as an agent that denies
shell, never reaches the plugin and stands. Any other native shell rule of an
agent or session is replaced by the binary's decision. The plugin denies a
command when the binary cannot run, so the guards fail closed. The peel exists
once, in shell-unwrap's Go binary, which the Claude, Codex, and Antigravity
hooks and the Pi extension share, and the audit asks it for its spellings. The
`opencode.unwrap` live scenarios run OpenCode on the compiled output.

OpenCode checks a file by its path relative to the session directory when it
is inside it and by its absolute path otherwise, so a native path rule needs
several spellings. The plugin therefore also answers every `read`, `edit`, and
`external_directory` evaluation, with the binary's decision for the files
under the path rules: the file tool decisions, `secret_paths`, and the
`workspace` directories. It resolves a relative path against the session
directory, and reads `<directory>/*`, OpenCode's name for an external
directory, as a file in it. An allow or a deny decides the evaluation, the
deny with the rule that made it. An ask leaves OpenCode's own effect: the
`* ask` of `read` and `edit`, the `*: ask` default and built-in allows (tool
output, tmp, config) of `external_directory`, or the allow of a later rule of
an agent, a session, a patch, or an approval the user saved. Without the
plugin every read and edit asks, and when the binary cannot run the plugin
denies them. `external_directory` gets a native rule only for
`workspace.unmatched: allow`, as `* allow`: a command OpenCode cannot analyze
asks for the resource `*`, which no path rule can judge. A path on another
machine (`name:/path`, with OpenCode's `machines` flag) is not judged and
keeps OpenCode's effect. With that flag a session's working directory can also
move away from the location the plugin resolves relative paths against.
`webfetch` and `websearch` keep their native `*` rules.

`patches/opencode.yaml` targets
`<home>/.config/opencode/opencode.json`. Patches preserve unnamed fields and
may contribute to a generated pointer where the contribution does not clash,
including adding read, edit, or external-directory rules, which stand where
the path rules do not deny. They cannot contribute command policy. Raw files below `target-config/opencode/raw/`
mirror below the OpenCode root; `opencode.json` is reserved for pointer
reconciliation.

Generated files use portable manifests; generated native values use pointer
plus semantic-hash ownership in `config_root/.coding-agents-native.json`.
