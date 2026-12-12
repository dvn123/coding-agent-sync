import stat
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from ..io import MANAGED_MANIFEST, is_incidental
from ..ir import Bare, Resolved, applies_to, resolve
from ..models import SyncContext
from ..output.patches import load_patch, merge_patches
from ..output.plan import (
    Diagnostic,
    ManifestMode,
    NativePatch,
    NativeValue,
    OwnedFile,
    OwnedTree,
    Plan,
)
from ..sources import (
    CommandPermission,
    Decision,
    McpServerSource,
    ModelPolicyTarget,
    PermissionSource,
    PermissionTool,
    SourceBundle,
    StrictModel,
    ToolName,
    resolve_model_policy,
)
from .permissions import fold_edit_write


class McpNative(StrictModel):
    # The command one target runs instead, such as an absolute path for an
    # agent that starts servers without the login shell's PATH.
    command: str | None = None


def mcp_servers(
    sources: SourceBundle, target: ToolName
) -> tuple[list[tuple[McpServerSource, dict[str, Any]]], list[Diagnostic]]:
    """Each server `target` receives, with its fields with empty ones left
    out: `command`, `args`, and `env` for a local server, `url` for a remote
    one."""
    resolved, diagnostics = resolve(target, sources.mcp_servers, McpNative, raw=False)
    return [
        (server.source, _mcp_fields(server.source, server.native.command))
        for server in resolved
    ], diagnostics


def mcp_tool_decisions(
    servers: list[tuple[McpServerSource, dict[str, Any]]],
) -> Iterator[tuple[str, str, Decision]]:
    """Each decided tool as its server id, its name, and its decision."""
    for server, _ in servers:
        for tool, decision in server.tools.items():
            yield server.id, tool, decision


def _mcp_fields(server: McpServerSource, command: str | None) -> dict[str, Any]:
    if server.url is not None:
        return {"url": server.url}
    return {
        "command": command or server.command,
        **({"args": list(server.args)} if server.args else {}),
        **({"env": dict(server.env)} if server.env else {}),
    }


def _bundled_paths(source_dir: Path) -> dict[Path, Path]:
    paths = {
        path.relative_to(source_dir): path
        for path in source_dir.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    return {
        relative: path
        for relative, path in paths.items()
        if not is_incidental(relative)
    }


def _executables(paths: Mapping[Path, Path]) -> frozenset[Path]:
    return frozenset(
        relative
        for relative, path in paths.items()
        if path.stat().st_mode & stat.S_IXUSR
    )


def bundled_files(source_dir: Path) -> tuple[dict[Path, bytes], frozenset[Path]]:
    """Bundled skill files by relative path, plus the owner-executable subset."""
    paths = _bundled_paths(source_dir)
    return (
        {relative: path.read_bytes() for relative, path in paths.items()},
        _executables(paths),
    )


def bundled_executables(source_dir: Path) -> frozenset[Path]:
    """The owner-executable bundled skill files, without reading them."""
    return _executables(_bundled_paths(source_dir))


def with_skill_scripts(
    sources: SourceBundle, target: str, root: Path, home: Path
) -> SourceBundle:
    """Allow each skill's bundled executables wherever a copy of them lives.

    A skill's scripts are canonical source, so the agent that loads the skill
    may run them: from where `target` deploys the skill, from the shared
    `~/.agents/skills` and each target's own skills directory, which hold the
    same files, and from the canonical source. A root below the home directory
    is written `~/`, which shell-unwrap matches in every spelling; a path that
    is not a portable token (a Windows drive, a space) is left out.
    """
    if not (permissions := sources.permissions):
        return sources
    seen = {rule.predicates for rule in permissions.commands.allow}
    added: list[CommandPermission] = []
    for skill in sources.skills:
        if not applies_to(skill, target):
            continue
        roots = dict.fromkeys(
            (root / "skills", shared_skills_root(home), skill.source_dir.parent)
        )
        bases = [
            f"~/{skills_root.relative_to(home).as_posix()}"
            if skills_root.is_relative_to(home)
            else skills_root.as_posix()
            for skills_root in roots
        ]
        for relative in sorted(bundled_executables(skill.source_dir)):
            for base in bases:
                path = f"{base}/{skill.source_dir.name}/{relative.as_posix()}"
                try:
                    rule = CommandPermission(command=path)
                except ValidationError:
                    continue
                if rule.predicates not in seen:
                    seen.add(rule.predicates)
                    added.append(rule)
    if not added:
        return sources
    commands = permissions.commands.model_copy(
        update={"allow": (*permissions.commands.allow, *added)}
    )
    return sources.model_copy(
        update={"permissions": permissions.model_copy(update={"commands": commands})}
    )


# Codex, OpenCode, and Pi all read `~/.agents/skills`; Claude does not.
SHARED_SKILL_READERS = ("codex", "opencode", "pi")


def shared_skills_root(home: Path) -> Path:
    return home / ".agents" / "skills"


def shared_skill(skill: Any) -> bool:
    """A skill every shared reader receives lands once, in the shared root;
    one that `only` narrows keeps each reader's own skills directory."""
    return all(applies_to(skill, target) for target in SHARED_SKILL_READERS)


def declared_trees(
    root: Path, roots: Iterable[tuple[str, ManifestMode]]
) -> list[OwnedTree]:
    """One manifest-owned tree per managed directory below `root`."""
    return [
        OwnedTree(root / name, (), root / name, manifest_mode=mode, declaration=True)
        for name, mode in roots
    ]


def frontmatter(
    source: Path,
    canonical: Mapping[str, Any],
    native: BaseModel,
    raw: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[Diagnostic, ...]]:
    typed = native.model_dump(exclude_none=True, by_alias=True)
    rendered = {**canonical, **typed}
    overlap = sorted(set(raw) & set(rendered))
    if overlap:
        return rendered, (
            Diagnostic(
                "error",
                "raw target fields shadow canonical or typed fields: "
                f"{', '.join(overlap)}",
                source,
            ),
        )
    diagnostics = (
        (Diagnostic("warning", "using unvalidated raw target fields", source),)
        if raw
        else ()
    )
    return {**rendered, **raw}, diagnostics


def skill_tree(skill: Any, root: Path, meta: Mapping[str, Any]) -> OwnedTree:
    """A skill's bundled files below `root`, with `meta` as its frontmatter."""
    files, executables = bundled_files(skill.source_dir)
    files[Path("SKILL.md")] = markdown(meta, skill.body)
    return OwnedTree(
        root / skill.source_dir.name,
        tuple(sorted(files.items(), key=lambda item: item[0].as_posix())),
        root,
        executables=executables,
    )


def command_tree(command: Any, root: Path, meta: Mapping[str, Any]) -> OwnedTree:
    """A command as a skill below `root`: its body alone, `meta` as its
    frontmatter."""
    return OwnedTree(
        root / command.stem,
        ((Path("SKILL.md"), markdown(meta, command.body)),),
        root,
    )


def markdown(meta: Mapping[str, Any], body: str) -> bytes:
    header = yaml.safe_dump(dict(meta), sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{header}\n---\n\n{body.rstrip()}\n".encode()


def native_patch(
    *,
    config_root: Path,
    target: str,
    path: Path,
    patch_name: str,
) -> tuple[NativePatch, tuple[Diagnostic, ...]]:
    committed = config_root / "patches" / f"{patch_name}.yaml"
    local = config_root / "patches.local" / f"{patch_name}.yaml"
    try:
        if local.exists() and stat.S_IMODE(local.stat().st_mode) != 0o600:
            raise ValueError(f"local patch must use mode 0600: {local}")
        patch = merge_patches(load_patch(committed), load_patch(local))
    except ValueError as exc:
        return NativePatch(target, path, (), committed), (
            Diagnostic("error", str(exc), local if local.exists() else committed),
        )
    return NativePatch(target, path, patch.operations, committed), ()


def raw_files(
    *,
    config_root: Path,
    target: str,
    root: Path,
    excluded: Iterable[Path],
) -> tuple[tuple[OwnedFile, ...], OwnedTree, tuple[Diagnostic, ...]]:
    source_root = config_root / "target-config" / target / "raw"
    declaration = OwnedTree(root, (), root, manifest_mode="file", declaration=True)
    if not source_root.exists():
        return (), declaration, ()
    if source_root.is_symlink() or not source_root.is_dir():
        return (
            (),
            declaration,
            (
                Diagnostic(
                    "error",
                    "raw target root must be a directory, not a symlink",
                    source_root,
                ),
            ),
        )
    forbidden = set(excluded)
    files: list[OwnedFile] = []
    diagnostics: list[Diagnostic] = []
    for source in sorted(source_root.rglob("*")):
        relative = source.relative_to(source_root)
        if source.is_symlink():
            diagnostics.append(
                Diagnostic("error", "raw target input may not be a symlink", source)
            )
        elif source.is_file():
            if relative.is_absolute() or ".." in relative.parts:
                diagnostics.append(
                    Diagnostic("error", "unsafe raw target path", source)
                )
            elif relative.name == MANAGED_MANIFEST:
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "raw target input may not be a managed manifest",
                        source,
                    )
                )
            elif relative in forbidden:
                diagnostics.append(
                    Diagnostic(
                        "error",
                        "raw target input conflicts with native pointer surface",
                        source,
                    )
                )
            else:
                files.append(OwnedFile(root / relative, source.read_bytes(), root))
    if files:
        diagnostics.append(
            Diagnostic(
                "warning",
                f"using {len(files)} unvalidated raw target file(s)",
                source_root,
            )
        )
    return tuple(files), declaration, tuple(diagnostics)


type Servers = list[tuple[McpServerSource, dict[str, Any]]]


def instructions(*sources: Any) -> bytes:
    """The bodies of a global and the rules that follow it, as one file."""
    return ("\n\n".join(source.body.rstrip() for source in sources) + "\n").encode()


def skill_fields(skill: Any, *keys: str) -> dict[str, Any]:
    """A skill's name and description, then each of `keys` it sets."""
    fields = {
        "license": skill.license,
        "paths": skill.paths,
        "metadata": skill.metadata,
        "disable-model-invocation": skill.disable_model_invocation,
    }
    return {
        "name": skill.name,
        "description": skill.description,
        **{key: fields[key] for key in keys if fields[key]},
    }


def portable_skill(
    target: ToolName, native: type[BaseModel], skill: Any, root: Path, *keys: str
) -> tuple[tuple[OwnedTree, ...], list[Diagnostic]]:
    """The skill's tree below `root`, if its native block for `target`
    validates, with each of `keys` it sets in its frontmatter."""
    resolved, diagnostics = resolve(target, [skill], native)
    if not resolved:
        return (), diagnostics
    meta, issues = frontmatter(
        skill.path,
        skill_fields(skill, "license", *keys, "metadata", "disable-model-invocation"),
        resolved[0].native,
        resolved[0].raw,
    )
    return (skill_tree(skill, root, meta),), [*diagnostics, *issues]


@dataclass
class Emitter:
    """One target's plan while its translator builds it.

    A path is relative to `root` unless absolute. `dirs` are the directories
    below `root` that a manifest owns, and `surfaces` the native files the
    target writes pointers into, each `native target: (path, patch name)`.
    """

    ctx: SyncContext
    target: ToolName
    label: str
    root: Path
    dirs: Mapping[str, ManifestMode]
    surfaces: Mapping[str, tuple[str | Path, str]]
    files: list[OwnedFile] = field(default_factory=list)
    trees: list[OwnedTree] = field(default_factory=list)
    values: list[NativeValue] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    patches: dict[str, NativePatch] = field(init=False)
    _patch_diagnostics: list[Diagnostic] = field(init=False)

    def __post_init__(self) -> None:
        self.trees += declared_trees(self.root, self.dirs.items())
        self.patches, self._patch_diagnostics = {}, []
        for target, (path, name) in self.surfaces.items():
            self.patches[target], issues = native_patch(
                config_root=self.ctx.config_root,
                target=target,
                path=self.root / path,
                patch_name=name,
            )
            self._patch_diagnostics += issues

    def error(self, message: str, source: Path | None = None) -> None:
        self.diagnostics.append(Diagnostic("error", message, source))

    def warn(self, message: str, source: Path | None = None) -> None:
        self.diagnostics.append(Diagnostic("warning", message, source))

    def resolve[S, N: BaseModel](
        self,
        sources: Iterable[S],
        native: type[N] = Bare,  # ty: ignore[invalid-parameter-default]
        *,
        raw: bool = True,
    ) -> list[Resolved[S, N]]:
        resolved, issues = resolve(self.target, sources, native, raw=raw)
        self.diagnostics += issues
        return resolved

    def meta(
        self,
        source: Path,
        canonical: Mapping[str, Any],
        native: BaseModel,
        raw: Mapping[str, Any],
    ) -> dict[str, Any]:
        meta, issues = frontmatter(source, canonical, native, raw)
        self.diagnostics += issues
        return meta

    def file(self, path: str | Path, content: bytes, **flags: bool) -> None:
        """A generated file, owned by the manifest of its declared directory,
        or of the root."""
        top = Path(path).parts[0]
        manifest = self.root / top if top in self.dirs else self.root
        self.files.append(OwnedFile(self.root / path, content, manifest, **flags))

    def set(self, target: str, pointer: tuple[str, ...], value: Any) -> None:
        path = self.root / self.surfaces[target][0]
        self.values.append(NativeValue(target, path, pointer, value))

    def set_each(
        self, target: str, prefix: tuple[str, ...], fields: Mapping[str, Any]
    ) -> None:
        for key, value in fields.items():
            self.set(target, (*prefix, key), value)

    def commands_as_skills[N: BaseModel](
        self,
        sources: SourceBundle,
        native: type[N] = Bare,  # ty: ignore[invalid-parameter-default]
    ) -> Iterator[Resolved[Any, N]]:
        """Each command this target serves as a skill. One that a skill already
        names is an error: both would share a directory and answer `/name`."""
        skills = {
            skill.name for skill in sources.skills if applies_to(skill, self.target)
        }
        for item in self.resolve(sources.commands, native):
            name = item.source.stem
            if name in skills:
                self.error(
                    f"command {name} collides with the skill of that name; both "
                    f"would answer /{name}",
                    item.source.path,
                )
            else:
                yield item

    def model_policy(
        self,
        sources: SourceBundle,
        item: Resolved[Any, Any],
        owned: Iterable[str],
        effort: str | None = "effort",
        also: Iterable[str] = (),
    ) -> ModelPolicyTarget | None:
        """The agent's model-policy entry for this target. The policy owns the
        `owned` native fields, and the portable effort where `effort` names
        it, so an agent that also sets one is an error."""
        policy = resolve_model_policy(sources, item.source, self.target)
        if policy is None:
            return None
        conflicts = {
            *(set(owned) & (item.block.native.keys() | item.raw.keys())),
            *also,
        }
        if effort and item.source.effort:
            conflicts.add(effort)
        if conflicts:
            self.error(
                f"model policy owns {self.label} fields: "
                + ", ".join(sorted(conflicts)),
                item.source.path,
            )
        return policy

    def folded_tools(
        self, permissions: PermissionSource | None
    ) -> dict[PermissionTool, Decision]:
        """The permission source's tool decisions, `edit` and `write` on one."""
        if permissions is None:
            return {}
        self.resolve([permissions])
        tools, note = fold_edit_write(permissions.tools, self.label)
        if note:
            self.warn(note, permissions.paths[0])
        return tools

    def mcp_servers(self, sources: SourceBundle) -> Servers:
        servers, issues = mcp_servers(sources, self.target)
        self.diagnostics += issues
        return servers

    def plan(self, also_excluded: Iterable[Path] = ()) -> Plan:
        """The finished plan, with the target's raw files, which may not shadow
        a native file below the root or one of `also_excluded`."""
        native = (self.root / path for path, _ in self.surfaces.values())
        raw, raw_tree, issues = raw_files(
            config_root=self.ctx.config_root,
            target=self.target,
            root=self.root,
            excluded=(
                *(
                    path.relative_to(self.root)
                    for path in native
                    if path.is_relative_to(self.root)
                ),
                *also_excluded,
            ),
        )
        return Plan(
            (*self.files, *raw),
            (*self.trees, raw_tree),
            tuple(self.values),
            tuple(self.patches.values()),
            (*self.diagnostics, *self._patch_diagnostics, *issues),
        )
