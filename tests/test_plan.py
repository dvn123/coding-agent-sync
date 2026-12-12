import re
from pathlib import Path

import pytest

from coding_agents_sync.io import (
    MANAGED_MANIFEST,
    ManagedEntryConflict,
    entry_hash,
    tree_hash,
    write_bytes,
)
from coding_agents_sync.output.native import prepare_plan_native
from coding_agents_sync.output.patches import Operation
from coding_agents_sync.output.plan import (
    NativePatch,
    NativeValue,
    OwnedFile,
    OwnedTree,
    Plan,
)
from coding_agents_sync.output.writer import preflight_plan
from coding_agents_sync.sync import Transaction, reconcile


def test_tree_hash_matches_written_tree(tmp_path: Path) -> None:
    files = {
        Path("SKILL.md"): b"skill",
        Path("a-b"): b"sorts between a and a/b",
        Path("a/b/c.py"): b"nested",
        Path("a/__pycache__/c.pyc"): b"incidental",
    }
    for relative, content in files.items():
        write_bytes(tmp_path / relative, content)

    assert tree_hash(files) == entry_hash(tmp_path, "dir")


def test_plan_rejects_file_collisions(tmp_path: Path) -> None:
    path = tmp_path / "target"
    plan = Plan(
        files=(
            OwnedFile(path, b"generated", tmp_path),
            OwnedFile(path, b"raw", tmp_path),
        )
    )

    with pytest.raises(ManagedEntryConflict, match="Overlapping generated paths"):
        preflight_plan(plan)


def test_plan_rejects_file_tree_ancestry(tmp_path: Path) -> None:
    path = tmp_path / "target"
    plan = Plan(
        files=(OwnedFile(path, b"generated", tmp_path),),
        trees=(OwnedTree(path / "tree", ((Path("child"), b"raw"),), tmp_path),),
    )

    with pytest.raises(ManagedEntryConflict, match="Overlapping generated paths"):
        preflight_plan(plan)


def test_plan_rejects_generated_manifest_collision(tmp_path: Path) -> None:
    root = tmp_path / "target"
    plan = Plan(files=(OwnedFile(root / MANAGED_MANIFEST, b"not a manifest", root),))

    with pytest.raises(ManagedEntryConflict, match="overlaps managed manifest"):
        preflight_plan(plan)


@pytest.mark.parametrize(
    "relative",
    (Path("../escape"), Path("/escape"), Path("")),
)
def test_plan_rejects_unsafe_owned_tree_entries(tmp_path: Path, relative: Path) -> None:
    plan = Plan(
        trees=(OwnedTree(tmp_path / "target", ((relative, b"raw"),), tmp_path),)
    )

    with pytest.raises(ValueError, match="unsafe OwnedTree file path"):
        preflight_plan(plan)


def test_plan_rejects_duplicate_owned_tree_entries(tmp_path: Path) -> None:
    plan = Plan(
        trees=(
            OwnedTree(
                tmp_path / "target",
                ((Path("same"), b"first"), (Path("same"), b"second")),
                tmp_path,
            ),
        )
    )

    with pytest.raises(ValueError, match="unsafe OwnedTree file path"):
        preflight_plan(plan)


def test_plan_rejects_relative_output_path() -> None:
    plan = Plan(files=(OwnedFile(Path("relative"), b"generated", Path(".")),))

    with pytest.raises(ValueError, match="OwnedFile path must be absolute"):
        preflight_plan(plan)


def test_plan_names_the_first_overlapping_path(tmp_path: Path) -> None:
    plan = Plan(
        files=(
            OwnedFile(tmp_path / "a", b"a", tmp_path),
            OwnedFile(tmp_path / "b", b"b", tmp_path),
            OwnedFile(tmp_path / "a" / "c", b"c", tmp_path),
        )
    )
    message = (
        f"Overlapping generated paths: {tmp_path / 'a' / 'c'} and {tmp_path / 'a'}"
    )

    with pytest.raises(ManagedEntryConflict, match=re.escape(message)):
        preflight_plan(plan)


def test_plan_rejects_native_path_above_portable_output(tmp_path: Path) -> None:
    output = tmp_path / "dir" / "file"
    plan = Plan(
        files=(OwnedFile(output, b"generated", tmp_path),),
        native_values=(NativeValue("fixture", tmp_path / "dir", ("x",), 1),),
    )
    message = f"Overlapping portable and native paths: {output} and {tmp_path / 'dir'}"

    with pytest.raises(ManagedEntryConflict, match=re.escape(message)):
        preflight_plan(plan)


@pytest.mark.parametrize(
    "pointers",
    [(("native",), ("native",)), (("native",), ("native", "child"))],
)
def test_plan_rejects_duplicate_or_ancestor_native_pointers(
    tmp_path: Path, pointers: tuple[tuple[str, ...], tuple[str, ...]]
) -> None:
    plan = Plan(
        native_values=tuple(
            NativeValue("fixture", tmp_path / "target.json", pointer, "generated")
            for pointer in pointers
        )
    )

    with pytest.raises(ValueError, match="Overlapping native pointers"):
        preflight_plan(plan)


def test_plan_rejects_raw_patch_overlapping_generated_value(tmp_path: Path) -> None:
    plan = Plan(
        native_values=(
            NativeValue("fixture", tmp_path / "target.json", ("native",), "generated"),
        ),
        native_patches=(
            NativePatch(
                "fixture",
                tmp_path / "target.json",
                (Operation("set", ("native",), "raw"),),
                tmp_path / "raw.yaml",
            ),
        ),
    )

    with pytest.raises(ValueError, match="Overlapping native pointers"):
        preflight_plan(plan)


def test_plan_rejects_shared_native_path_before_writes(tmp_path: Path) -> None:
    path = tmp_path / "target.json"
    plan = Plan(
        native_values=(
            NativeValue("alpha", path, ("alpha",), 1),
            NativeValue("beta", path, ("beta",), 2),
        )
    )

    with pytest.raises(ValueError, match="conflicting native surface target"):
        reconcile(config_root=tmp_path / "config-root", plan=plan)

    assert not path.exists()
    assert not (tmp_path / "config-root/.coding-agents-native.json").exists()


def test_plan_rejects_owned_file_overlapping_native_value(tmp_path: Path) -> None:
    path = tmp_path / "target.json"
    plan = Plan(
        files=(OwnedFile(path, b'{"raw": true}\n', tmp_path),),
        native_values=(NativeValue("fixture", path, ("native",), "generated"),),
    )

    with pytest.raises(ManagedEntryConflict, match="portable and native"):
        preflight_plan(plan)


def test_plan_rejects_owned_tree_overlapping_native_patch(tmp_path: Path) -> None:
    root = tmp_path / "target"
    plan = Plan(
        trees=(
            OwnedTree(root, ((Path("config.json"), b'{"raw": true}\n'),), tmp_path),
        ),
        native_patches=(
            NativePatch(
                "fixture",
                root / "config.json",
                (Operation("set", ("native",), "raw"),),
                tmp_path / "raw.yaml",
            ),
        ),
    )

    with pytest.raises(ManagedEntryConflict, match="portable and native"):
        preflight_plan(plan)


def test_native_value_path_is_explicit_in_the_plan(tmp_path: Path) -> None:
    path = tmp_path / "native.json"
    plan = prepare_plan_native(
        config_root=tmp_path / "config-root",
        native_values=(NativeValue("fixture", path, ("enabled",), True),),
        native_patches=(),
    )

    assert plan.candidates[0].path == path


def test_reconcile_builds_a_write_free_transaction(tmp_path: Path) -> None:
    portable = tmp_path / "home" / "generated.md"
    native = tmp_path / "home" / "native.json"
    plan = Plan(
        files=(OwnedFile(portable, b"generated", portable.parent),),
        native_values=(NativeValue("fixture", native, ("enabled",), True),),
    )

    transaction = reconcile(config_root=tmp_path / "config", plan=plan)

    assert isinstance(transaction, Transaction)
    assert transaction.plan is plan
    assert portable in transaction.drift
    assert native in transaction.drift
    assert not portable.exists()
    assert not native.exists()
