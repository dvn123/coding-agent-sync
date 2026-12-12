import io
import json
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import tomlkit
import yaml

from ..io import (
    MANAGED_MANIFEST,
    ManagedEntryConflict,
    content_hash,
    entry_hash,
    is_incidental,
    load_manifest,
    safe_load_yaml,
    split_frontmatter,
    sync_manifested_entries,
    tree_hash,
    write_bytes,
)
from .patches import Pointer, contributes_to_generated, touches
from .plan import ManifestMode, OwnedFile, OwnedTree, Plan


def _validate_structured(path: Path, data: bytes) -> None:
    try:
        # Decode as Path.read_text would read it back once written.
        content = io.TextIOWrapper(io.BytesIO(data)).read()
    except UnicodeDecodeError as exc:
        raise ManagedEntryConflict(
            f"Invalid generated file encoding: {path}: {exc}"
        ) from None
    try:
        if path.suffix == ".json":
            parsed = json.loads(content)
            if not isinstance(parsed, dict):
                raise ValueError
        elif path.suffix == ".toml":
            parsed = tomlkit.parse(content)
            if not isinstance(parsed, Mapping):
                raise ValueError
        elif path.suffix in {".yaml", ".yml"}:
            safe_load_yaml(content)
        elif path.suffix == ".md":
            header, _ = split_frontmatter(content)
            if header is not None and not isinstance(safe_load_yaml(header), dict):
                raise ValueError
    except OSError, ValueError, yaml.YAMLError:
        raise ManagedEntryConflict(
            f"Invalid generated structured file: {path}"
        ) from None


def _prune_tree(target: Path, expected_files: set[Path]) -> None:
    if not target.exists() or target.is_symlink():
        return
    for child in sorted(
        target.rglob("*"), key=lambda path: len(path.parts), reverse=True
    ):
        rel = child.relative_to(target)
        if is_incidental(rel):
            continue
        if child.is_file() or child.is_symlink():
            if rel not in expected_files:
                child.unlink()
        elif child.is_dir():
            with suppress(OSError):
                child.rmdir()


def _write_owned_tree(tree: OwnedTree, destination: Path | None = None) -> None:
    target = destination or tree.root
    if target.is_symlink():
        return
    target.mkdir(parents=True, exist_ok=True)
    files = dict(tree.files)
    for relative, content in files.items():
        write_bytes(target / relative, content, executable=relative in tree.executables)
    _prune_tree(target, set(files))


def _generated_trees(plan: Plan) -> list[OwnedTree]:
    return [tree for tree in plan.trees if not tree.declaration]


def _managed_groups(plan: Plan) -> dict[tuple[Path, ManifestMode], set[str]]:
    """Each manifest root and mode, with the entry names generated below it."""
    groups: dict[tuple[Path, ManifestMode], set[str]] = {}
    for tree in plan.trees:
        names = groups.setdefault((tree.manifest_root, tree.manifest_mode), set())
        if not tree.declaration:
            names.add(tree.root.relative_to(tree.manifest_root).as_posix())
    for file in plan.files:
        groups.setdefault((file.manifest_root, "file"), set()).add(
            file.path.relative_to(file.manifest_root).as_posix()
        )
    return groups


def _output_paths(plan: Plan) -> list[Path]:
    return [
        *(file.path for file in plan.files),
        *(tree.root for tree in _generated_trees(plan)),
    ]


def _content_paths(plan: Plan) -> list[Path]:
    return [
        *(file.path for file in plan.files),
        *(
            tree.root / relative
            for tree in _generated_trees(plan)
            for relative, _ in tree.files
        ),
    ]


def _paths_overlap(path: Path, other: Path) -> bool:
    return path == other or path in other.parents or other in path.parents


class _PathIndex:
    """Paths and all their ancestors, to test overlap without a pairwise scan."""

    def __init__(self, paths: Iterable[Path] = ()) -> None:
        self.paths: set[Path] = set()
        self.ancestors: set[Path] = set()
        for path in paths:
            self.add(path)

    def add(self, path: Path) -> None:
        self.paths.add(path)
        self.ancestors.update(path.parents)

    def overlaps(self, path: Path) -> bool:
        return (
            path in self.paths
            or path in self.ancestors
            or not self.paths.isdisjoint(path.parents)
        )


def _first_overlap(path: Path, candidates: Iterable[Path]) -> Path:
    return next(other for other in candidates if _paths_overlap(path, other))


def _absolute(path: Path, label: str) -> None:
    if not path.is_absolute():
        raise ValueError(f"{label} must be absolute: {path}")


def _managed_name(path: Path, root: Path, label: str) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError(f"{label} must be inside its manifest root: {path}") from None
    if not relative.parts:
        raise ValueError(f"{label} cannot equal its manifest root: {path}")


def _validate_paths(plan: Plan) -> None:
    for file in plan.files:
        _absolute(file.path, "OwnedFile path")
        _absolute(file.manifest_root, "OwnedFile manifest root")
        _managed_name(file.path, file.manifest_root, "OwnedFile path")
    for tree in plan.trees:
        _absolute(tree.root, "OwnedTree root")
        _absolute(tree.manifest_root, "OwnedTree manifest root")
        if not tree.declaration:
            _managed_name(tree.root, tree.manifest_root, "OwnedTree root")
        seen: set[Path] = set()
        for relative, _ in tree.files:
            if (
                not relative.parts
                or relative.is_absolute()
                or ".." in relative.parts
                or relative in seen
            ):
                raise ValueError(f"unsafe OwnedTree file path: {relative}")
            seen.add(relative)
    for value in plan.native_values:
        _absolute(value.path, "NativeValue path")
    for patch in plan.native_patches:
        _absolute(patch.path, "NativePatch path")


def _validate_native_pointers(plan: Plan) -> None:
    # Generated pointers own their output outright, so any overlap between two
    # of them is ambiguous. A patch may additionally contribute to a generated
    # pointer, but only by agreeing with it or adding to a container the
    # compiler owns; see patches.contributes_to_generated.
    generated = [
        (value.target, value.path, value.pointer, value.value)
        for value in plan.native_values
    ]
    operations = [
        (patch.target, patch.path, operation)
        for patch in plan.native_patches
        for operation in patch.operations
    ]
    # Only pointers into the same file can overlap, so group them by path.
    generated_by_path: dict[Path, list[tuple[Pointer, Any]]] = {}
    for target, path, pointer, value in generated:
        earlier_generated = generated_by_path.setdefault(path, [])
        if any(touches(pointer, other) for other, _ in earlier_generated):
            raise ValueError(f"Overlapping native pointers: {target} {pointer}")
        earlier_generated.append((pointer, value))
    operations_by_path: dict[Path, list[Pointer]] = {}
    for target, path, operation in operations:
        earlier_operations = operations_by_path.setdefault(path, [])
        if any(touches(operation.pointer, other) for other in earlier_operations):
            raise ValueError(
                f"Overlapping native pointers: {target} {operation.pointer}"
            )
        earlier_operations.append(operation.pointer)
        for pointer, value in generated_by_path.get(path, ()):
            if not touches(operation.pointer, pointer):
                continue
            if not contributes_to_generated(operation, pointer, value):
                raise ValueError(
                    f"Overlapping native pointers: {target} {operation.pointer}"
                )


def _validate_plan(plan: Plan) -> None:
    _validate_paths(plan)
    for diagnostic in plan.diagnostics:
        if diagnostic.level == "error":
            source = f": {diagnostic.source}" if diagnostic.source else ""
            raise ValueError(f"{diagnostic.message}{source}")

    paths = _output_paths(plan)
    earlier = _PathIndex()
    for index, path in enumerate(paths):
        if earlier.overlaps(path):
            other = _first_overlap(path, paths[:index])
            raise ManagedEntryConflict(
                f"Overlapping generated paths: {path} and {other}"
            )
        earlier.add(path)

    content_paths = _content_paths(plan)
    content = _PathIndex(content_paths)
    for root, _ in _managed_groups(plan):
        manifest = root / MANAGED_MANIFEST
        if content.overlaps(manifest):
            path = _first_overlap(manifest, content_paths)
            raise ManagedEntryConflict(
                f"Generated output overlaps managed manifest: {path} and {manifest}"
            )

    _validate_native_pointers(plan)
    for path in [
        *(value.path for value in plan.native_values),
        *(patch.path for patch in plan.native_patches),
    ]:
        if earlier.overlaps(path):
            output = _first_overlap(path, paths)
            raise ManagedEntryConflict(
                f"Overlapping portable and native paths: {output} and {path}"
            )


def _native_paths(plan: Plan) -> frozenset[Path]:
    """Files the plan writes native values into. A manifest entry for one of
    them is released, not pruned: the file changed owner, as a raw
    `hooks.json` does when it becomes a native pointer surface."""
    return frozenset(
        (
            *(value.path for value in plan.native_values),
            *(patch.path for patch in plan.native_patches if patch.operations),
        )
    )


def preflight_plan(plan: Plan) -> None:
    _validate_plan(plan)
    native = _native_paths(plan)
    producers: dict[Path, OwnedFile | OwnedTree] = {
        **{file.path: file for file in plan.files},
        **{tree.root: tree for tree in _generated_trees(plan)},
    }
    for (root, mode), current in _managed_groups(plan).items():
        previous = load_manifest(root / MANAGED_MANIFEST)
        desired: dict[str, str] = {}
        structured: dict[Path, bytes] = {}
        # Hash and parse each entry as it would be written, without writing it.
        for name in current:
            target = root / name
            producer = producers.get(target)
            if producer is None:
                raise ManagedEntryConflict(f"Missing generated {mode}: {target}")
            # A file is no directory and a tree no file, so a mode mismatch
            # finds nothing to hash.
            hash_: str | None
            if isinstance(producer, OwnedFile):
                hash_ = content_hash(producer.content) if mode == "file" else None
                if producer.structured:
                    structured[target] = producer.content
            else:
                files = dict(producer.files)
                hash_ = tree_hash(files) if mode == "dir" else None
                structured.update(
                    (target / relative, content) for relative, content in files.items()
                )
            if hash_ is None:
                raise ManagedEntryConflict(f"Missing generated {mode}: {target}")
            desired[name] = hash_
        for path, content in structured.items():
            _validate_structured(path, content)
        for name in current - set(previous):
            target = root / name
            actual = entry_hash(target, mode)
            if (target.exists() or target.is_symlink()) and actual != desired[name]:
                raise ManagedEntryConflict(
                    f"Refusing to claim unmanifested generated {mode}: {target}"
                )
        for name, expected in previous.items():
            if name not in current and root / name in native:
                continue
            actual = entry_hash(root / name, mode)
            if actual is not None and actual not in {expected, desired.get(name)}:
                raise ManagedEntryConflict(
                    f"Refusing to replace modified generated {mode}: {root / name}"
                )


def plan_drift(plan: Plan) -> tuple[Path, ...]:
    drift: set[Path] = set()
    for file in plan.files:
        if not file.path.is_file() or file.path.read_bytes() != file.content:
            drift.add(file.path)
    for tree in _generated_trees(plan):
        actual = (
            {
                relative
                for path in tree.root.rglob("*")
                if path.is_file()
                and not is_incidental(relative := path.relative_to(tree.root))
            }
            if tree.root.is_dir()
            else set()
        )
        if actual != {relative for relative, _ in tree.files} or any(
            (tree.root / relative).read_bytes() != content
            for relative, content in tree.files
            if (tree.root / relative).is_file()
        ):
            drift.add(tree.root)
    for (root, mode), current in _managed_groups(plan).items():
        manifest_path = root / MANAGED_MANIFEST
        manifest = load_manifest(manifest_path)
        if set(manifest) != current or any(
            expected != entry_hash(root / name, mode)
            for name, expected in manifest.items()
        ):
            drift.add(manifest_path)
    return tuple(sorted(drift))


def write_plan(plan: Plan) -> None:
    for file in plan.files:
        write_bytes(file.path, file.content, executable=file.executable)
    for tree in _generated_trees(plan):
        _write_owned_tree(tree)


def publish_plan_manifests(plan: Plan) -> None:
    native = _native_paths(plan)
    for (root, mode), current in _managed_groups(plan).items():
        sync_manifested_entries(root, current, mode, native)
