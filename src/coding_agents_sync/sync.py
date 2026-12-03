import sys
from dataclasses import dataclass
from pathlib import Path

from .audit import audit_sources
from .models import SyncContext
from .output.native import (
    NativePlan,
    apply_native_candidates,
    prepare_plan_native,
    publish_native_manifest,
)
from .output.plan import Plan, merge_plans
from .output.writer import (
    plan_drift,
    preflight_plan,
    publish_plan_manifests,
    write_plan,
)
from .preview import plan_diff
from .sources import load_sources, with_home_paths
from .targets import (
    compile_antigravity,
    compile_claude,
    compile_codex,
    compile_cursor,
    compile_opencode,
    compile_pi,
    compile_shared_skills,
)


@dataclass(frozen=True)
class Transaction:
    plan: Plan
    native_plan: NativePlan
    drift: tuple[Path, ...]


def reconcile(*, config_root: Path, plan: Plan) -> Transaction:
    preflight_plan(plan)
    native_plan = prepare_plan_native(
        config_root=config_root,
        native_values=plan.native_values,
        native_patches=plan.native_patches,
    )
    return Transaction(plan, native_plan, (*plan_drift(plan), *native_plan.drift))


def apply_transaction(transaction: Transaction) -> None:
    write_plan(transaction.plan)
    apply_native_candidates(transaction.native_plan)
    publish_plan_manifests(transaction.plan)
    publish_native_manifest(transaction.native_plan)


def run_sync(
    *, config_root: Path, home: Path, check: bool = False, diff: bool = False
) -> tuple[Path, ...]:
    ctx = SyncContext(config_root=config_root, home=home)
    sources = load_sources(ctx.config_root)
    if sources.permissions is not None:
        sources = sources.model_copy(
            update={"permissions": with_home_paths(sources.permissions, home)}
        )
    plan = merge_plans(
        compile_claude(ctx, sources),
        compile_cursor(ctx, sources),
        compile_opencode(ctx, sources),
        compile_codex(ctx, sources),
        compile_pi(ctx, sources),
        compile_antigravity(ctx, sources),
        compile_shared_skills(ctx, sources),
        Plan((), (), (), (), tuple(audit_sources(sources))),
    )
    for diagnostic in plan.diagnostics:
        if diagnostic.level == "warning":
            source = f": {diagnostic.source}" if diagnostic.source else ""
            print(f"Warning: {diagnostic.message}{source}", file=sys.stderr)
    transaction = reconcile(config_root=config_root, plan=plan)
    if diff:
        sys.stdout.writelines(plan_diff(plan, transaction.native_plan))
    if check or diff:
        return transaction.drift
    apply_transaction(transaction)
    return ()
