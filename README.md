# Coding Agents Sync

Coding Agents Sync is an installable Python CLI that compiles one external
Markdown and YAML configuration tree into user-level configuration for Claude
Code, ChatGPT Desktop / Codex, OpenCode, Pi, and Antigravity. It preserves
target-native fields, writes only declared outputs, and refuses to replace
modified managed content.

This repository contains the compiler, target knowledge, documentation, and
tests. It intentionally contains no user configuration or machine
orchestration.

## Installation

Install from a local checkout with uv:

```sh
uv tool install /path/to/coding-agents-sync
```

The installed command runs directly:

```sh
coding-agents-sync
coding-agents-sync --check
```

`--check` reports drift and exits nonzero without writing. `--diff` also prints
each pending change as a unified diff, with native config files counted by line.
Every run refuses a source that holds a bidirectional-control or invisible tag
character, and warns about other hidden characters and about a skill link to a
file the skill does not ship.
`coding-agents-check` runs this repository's development validation suite. Live
probes of installed agents and the permission audit live in the separate
`coding-agent-capabilities` project.

## Configuration

For a fresh setup, copy the [portable starter](examples/portable/) into an empty
source directory. It includes shared instructions, a skill with ChatGPT UI
metadata, a reviewer agent, and a parent Codex sandbox patch. It contains no
credentials or machine-specific paths. Do not copy over an existing source tree.

```sh
cp -R /path/to/coding-agents-sync/examples/portable /path/to/my-agent-config
coding-agents-sync --config-root /path/to/my-agent-config --check
coding-agents-sync --config-root /path/to/my-agent-config
```

The first `--check` reports expected drift before writing anything. For a
preview in an isolated home, add `--home /path/to/preview-home`. Use the same
source root for subsequent runs because it holds the ownership manifest.
Restart ChatGPT Desktop or start a fresh Codex session after applying.

ChatGPT Desktop and Codex share the `codex` target and `.codex` paths. Do not
enable an automatic import as a second writer for the same managed settings.
Sign in, authorize MCP connections, and review plugin hook trust in the host;
sync does not copy account state. See
[the target reference](docs/targets/codex.md) for typed metadata, dependencies,
agent controls, model policies, and limits.

The default configuration root is:

1. `$XDG_CONFIG_HOME/coding-agents` when `XDG_CONFIG_HOME` is non-empty.
2. `~/.config/coding-agents` otherwise.

Override the configuration and generated-target roots independently:

```sh
coding-agents-sync \
  --config-root /path/to/coding-agents \
  --home /path/to/isolated-home
```

`--home` defaults to the current user's home. It controls only generated tool
targets. The source tree, committed patches, local patches, target fragments,
and native ownership manifest always resolve from `config_root`.

A complete external configuration may use:

```text
global/AGENTS.md
rules/*.md
skills/*/SKILL.md
commands/*.md
agents/*.md
permissions/policy.yaml
permissions/commands/*.yaml
permissions.local/*.yaml
mcp/*.yaml
mcp.local/*.yaml
patches/*.yaml
patches.local/*.yaml
target-config/<target>/raw/*
```

A source's directory gives its kind and its file name gives its name, so a
source carries no schema, kind, or id header. A source shares only portable
intent. Each source may instead use a strict typed native block, or an
explicitly unvalidated raw native block, under
`targets.<claude|codex|opencode|pi|antigravity>`. A lossy portable projection
requires listing the field in `targets.<target>.omit`. Raw target files live
under `target-config/<target>/raw/` and remain visibly unvalidated.

Files under `patches.local/` and `mcp.local/` must have mode `0600`. The CLI
consumes plain YAML patches and does not render templates. Local permission
fragments merge with committed fragments before validation. See
[the source schema](docs/source-format.md) and the
[target references](docs/targets/) for the supported fields and lowering
behavior.

## Ownership

Portable generated roots use `.coding-agents-managed.json` manifests. The
compiler prunes only previously manifested entries and rejects modified managed
content. Unmanifested siblings remain untouched. Files that using a tree leaves
behind (`__pycache__`, `*.pyc`, `.DS_Store`) are neither content nor edits:
they never cause drift or a conflict and are never copied from sources.

Native configuration is reconciled at named JSON/TOML pointers, recorded in
`config_root/.coding-agents-native.json`. A generated list (permission rules,
the OpenCode `instructions` glob, Codex writable roots) owns only its own
entries: entries a tool or person adds are kept ahead of the generated ones,
and patch `extend` entries are owned with them. Any other generated value is
owned whole by semantic hash, and an existing value that differs is refused
rather than overwritten. Unnamed native fields remain tool-owned. A manifest
may still hold `cursor*` entries; the compiler ignores them and leaves those
files alone.

Generated targets remain rooted below `home`:

```text
.claude/
.claude.json
.codex/
.config/opencode/
.pi/agent/
.gemini/config/
.gemini/antigravity-cli/settings.json
```

Pi has no permission system or named agents of its own. When the source needs
either, the compiler adds two pinned Pi packages to `.pi/agent/settings.json`;
see [the Pi target reference](docs/targets/pi.md).

The Antigravity App and CLI share `.gemini/config/`, where shell-unwrap's hook
carries the command policy. The file, web, and MCP rules and the
agent mode go to the CLI's `.gemini/antigravity-cli/settings.json`; see
[the Antigravity target reference](docs/targets/antigravity.md).

Grok Build (the `grok` CLI) reads the Claude target's files itself. The
compiler only turns off its reading of `~/.cursor`, in `.grok/config.toml`; see
[the Grok reference](docs/targets/grok.md).

## Development

The project requires Python 3.14 and uses uv. Emitting permissions builds
shell-unwrap's hook from a checkout of <https://github.com/dvn123/shell-unwrap>
beside this repository (or at `SHELL_UNWRAP_SOURCE`), so a sync that emits them
and the tests need that checkout and Go 1.26 or later. Go fetches the two
modules `go.sum` pins on the first build; the binary is cached by source and
Go version:

```sh
uv sync --locked
uv run --locked coding-agents-check
uv build
```

The validation command runs Ruff formatting, Ruff linting, ty, and
pytest. It does not launch installed coding agents; the
`coding-agent-capabilities` project does that.

`just lint` formats every file type, then runs the linters, with the
[prek](https://prek.j178.dev) hooks in `.pre-commit-config.yaml`; run
`prek install` once per clone so commits run them too.
