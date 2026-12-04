# Grok CLI

Grok Build is the `grok` CLI. It is not a target a source names: it receives
no `only` entry, `targets` block, or omit.

Grok reads Claude Code's files by default, so it takes the
[Claude target](claude-code.md)'s output as written:

| Source | What Grok loads |
| --- | --- |
| Global, rules | `<home>/.claude/CLAUDE.md` and `<home>/.claude/rules/*.md` |
| Skills, commands | `<home>/.claude/skills/`, and the shared `<home>/.agents/skills/` |
| Agents | `<home>/.claude/agents/` |
| Permissions | `permissions` in `<home>/.claude/settings.json`, and shell-unwrap's `PreToolUse` hook there |
| MCP servers | `mcpServers` in `<home>/.claude.json` |

A source with `only` that leaves Claude out does not reach Grok, and one for
Claude alone does.

Grok also reads Cursor's files in `~/.cursor`, which the compiler does not
write. It turns that half off in `<home>/.grok/config.toml`, so a stray file
there does not load beside Claude's:

```toml
[compat.cursor]
skills = false
rules = false
agents = false
mcps = false
hooks = false
```

The `grok` patch writes any other key of that file. Raw files are not
supported.

`grok inspect` lists what Grok discovers. Checked against Grok 2.0.9 with the
test fixture compiled into an empty home: it loads the Claude instructions,
rules, skill, agent, server, hook, and every permission rule.
