"""Bulk apply orchestration for planned target changes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from untaped.sdk import ErrorCategory, UntapedError, attribution, bounded_map, q
from untaped_recipe.application.apply_recipe import ApplyRecipe, StepFailedError
from untaped_recipe.application.inputs import (
    InputResolutionResult,
    has_secret_inputs,
    prepare_input_resolution,
    resolve_global_values,
    resolve_target_inputs,
)
from untaped_recipe.application.targets import Target, dedupe_targets
from untaped_recipe.domain.plan import TargetPlan
from untaped_recipe.domain.recipe import RecipeFile
from untaped_recipe.errors import RecipeError
from untaped_values.api import Ask, InputError

SECRET_DIAGNOSTIC_SUPPRESSED = "diagnostic suppressed for target with secret inputs"
SECRET_ERROR_SUPPRESSED = (
    "target planning failed; diagnostic suppressed for target with secret inputs"
)

#: An error's kind in words, for a failure whose own text is withheld.
_KINDS = {
    ErrorCategory.INVALID: "a template, path or input is invalid",
    ErrorCategory.NOT_FOUND: "a file or hook it names was not found",
    ErrorCategory.FAILED: "a hook failed",
    ErrorCategory.CONFLICT: "it conflicts with the target's files",
}


@dataclass(frozen=True)
class ResolvedTarget:
    """One deduplicated target with its resolved inputs, or the error resolving them."""

    target: Target
    inputs: InputResolutionResult | None = None
    error: str = ""
    failure: RecipeError | None = None


def resolve_targets(
    recipe: RecipeFile,
    targets: list[Target],
    *,
    inputs: dict[str, object],
    input_from: dict[str, str] | None = None,
    ask: Ask | None = None,
) -> list[ResolvedTarget]:
    """Resolve every target's inputs serially, in target order, before any planning.

    Prompts (global inputs first, then each target's) therefore never race
    each other or a progress display, and a cancelled prompt propagates to
    abort the whole run. A resolution failure (a :class:`RecipeError` such as
    a bad input source, or a plain ``ValueError``) only fails its own target.
    """
    config = prepare_input_resolution(
        recipe, fixed_values=inputs, input_from=input_from or {}, ask=ask
    )
    global_values = resolve_global_values(recipe, config)
    resolved: list[ResolvedTarget] = []
    for target in dedupe_targets(targets):
        try:
            result = resolve_target_inputs(
                recipe, target, config=config, global_values=global_values
            )
        except (RecipeError, InputError, ValueError) as exc:
            resolved.append(ResolvedTarget(target=target, error=str(exc), failure=_failure(exc)))
        else:
            resolved.append(ResolvedTarget(target=target, inputs=result))
    return resolved


class RunBulkApply:
    """Plan a recipe across many target directories."""

    def __init__(self, planner: ApplyRecipe) -> None:
        self._planner = planner

    def plan(
        self,
        *,
        recipe: RecipeFile,
        recipe_dir: Path,
        local_hook_project: Path | None,
        targets: list[Target],
        inputs: dict[str, object],
        input_from: dict[str, str] | None = None,
        ask: Ask | None = None,
        parallel: int = 1,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> list[TargetPlan]:
        """Resolve inputs (see :func:`resolve_targets`), then plan every target."""
        return self.plan_resolved(
            recipe=recipe,
            recipe_dir=recipe_dir,
            local_hook_project=local_hook_project,
            resolved=resolve_targets(
                recipe, targets, inputs=inputs, input_from=input_from, ask=ask
            ),
            parallel=parallel,
            on_progress=on_progress,
        )

    def plan_resolved(
        self,
        *,
        recipe: RecipeFile,
        recipe_dir: Path,
        local_hook_project: Path | None,
        resolved: list[ResolvedTarget],
        parallel: int = 1,
        on_progress: Callable[[int, int], None] | None = None,
        on_abort: Callable[[], None] | None = None,
    ) -> list[TargetPlan]:
        """Return a plan or error row for every resolved target, planning in parallel.

        ``on_abort`` runs when planning is interrupted, before waiting for the
        targets still being planned: it should end their hooks.
        """
        plans: dict[int, TargetPlan] = {}

        def record(index: int, plan: TargetPlan) -> None:
            plans[index] = plan
            if on_progress is not None:
                on_progress(len(plans), len(resolved))

        bounded_map(
            lambda index: self._plan_one(recipe, recipe_dir, local_hook_project, resolved[index]),
            range(len(resolved)),
            concurrency=max(1, parallel),
            on_each=record,
            on_abort=on_abort,
        )
        return [plans[index] for index in range(len(resolved))]

    def _plan_one(
        self,
        recipe: RecipeFile,
        recipe_dir: Path,
        local_hook_project: Path | None,
        item: ResolvedTarget,
    ) -> TargetPlan:
        target = item.target
        if item.inputs is None:
            return TargetPlan(
                target=target.path, status="error", error=item.error, failure=item.failure
            )
        try:
            plan = self._planner(
                recipe=recipe,
                recipe_dir=recipe_dir,
                local_hook_project=local_hook_project,
                target=target.path,
                inputs=item.inputs.values,
            )
            return _suppress_secret_diagnostics(
                recipe,
                plan.model_copy(update={"display_inputs": item.inputs.display_values}),
            )
        except Exception as exc:
            display_inputs = item.inputs.display_values
            secret = has_secret_inputs(recipe.inputs, display_inputs)
            error = _withheld(recipe, exc, display_inputs) if secret else str(exc)
            return TargetPlan(
                target=target.path,
                status="error",
                error=error,
                failure=_failure(exc, message=error if secret else None),
                display_inputs=display_inputs,
            )


def _withheld(recipe: RecipeFile, exc: Exception, display_inputs: dict[str, object]) -> str:
    """Say where planning failed and the error's kind, never its text.

    The text of a failure may carry a secret input's value (a hook's
    message, a rendered path), so only what the recipe file declares (the
    step, the secret inputs' names) and the error's category are said.
    """
    where = exc.step if isinstance(exc, StepFailedError) else "planning"
    category = exc.category if isinstance(exc, UntapedError) else ErrorCategory.INVALID
    kind = _KINDS.get(category, f"a {category.value} error")
    names = sorted(
        name for name in display_inputs if (spec := recipe.inputs.get(name)) and spec.secret
    )
    one = len(names) == 1
    noun = "the secret input" if one else "the secret inputs"
    placeholder = "a placeholder value" if one else "placeholder values"
    return (
        f"{where} failed: {kind}; the reason is withheld because it may contain "
        f"{noun} {', '.join(q(name) for name in names)} "
        f"(run again with {placeholder} to see it)"
    )


def _failure(exc: Exception, *, message: str | None = None) -> RecipeError:
    """The error behind a failed target, keeping a typed error's category.

    A plain exception is invalid local input (like ``report_config_errors``
    treats one); ``message`` replaces the text (a suppressed diagnostic).
    """
    if isinstance(exc, RecipeError) and message is None:
        return exc
    return RecipeError(message or str(exc), **attribution(exc))


def _suppress_secret_diagnostics(
    recipe: RecipeFile,
    plan: TargetPlan,
) -> TargetPlan:
    if not has_secret_inputs(recipe.inputs, plan.display_inputs):
        return plan
    return plan.model_copy(
        update={
            "error": SECRET_ERROR_SUPPRESSED if plan.error else "",
            "warnings": ((SECRET_DIAGNOSTIC_SUPPRESSED,) if plan.warnings else ()),
        }
    )
