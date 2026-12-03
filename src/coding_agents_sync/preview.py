"""What a sync would change, as unified diffs.

`--check` names the drifted paths; this shows the edits before they are
written.
"""

import difflib
from collections.abc import Iterator
from pathlib import Path

from .io import is_incidental
from .output.native import NativePlan
from .output.plan import Plan


def _text(content: bytes) -> list[str] | None:
    try:
        return content.decode().splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def _diff(path: Path, wanted: bytes) -> Iterator[str]:
    current = path.read_bytes() if path.is_file() else None
    if current == wanted:
        return
    old, new = _text(current or b""), _text(wanted)
    if old is None or new is None:
        yield f"binary {'changed' if current is not None else 'added'}: {path}\n"
        return
    yield from difflib.unified_diff(
        old,
        new,
        str(path) if current is not None else "/dev/null",
        str(path),
    )


def plan_diff(plan: Plan, native: NativePlan) -> Iterator[str]:
    """Each file the plan would add, change, or delete."""
    for file in plan.files:
        yield from _diff(file.path, file.content)
    for tree in plan.trees:
        if tree.declaration:
            continue
        for relative, content in tree.files:
            yield from _diff(tree.root / relative, content)
        wanted = {relative for relative, _ in tree.files}
        if tree.root.is_dir():
            for path in sorted(tree.root.rglob("*")):
                relative = path.relative_to(tree.root)
                if (
                    path.is_file()
                    and relative not in wanted
                    and not is_incidental(relative)
                ):
                    yield f"deleted: {path}\n"
    # A native config can change by thousands of permission rules, so it is
    # counted, not printed.
    for candidate in native.candidates:
        if candidate.changed:
            lines = list(_diff(candidate.path, candidate.content))[2:]
            added = sum(line.startswith("+") for line in lines)
            removed = sum(line.startswith("-") for line in lines)
            yield f"changed: {candidate.path} (+{added} -{removed} lines)\n"
