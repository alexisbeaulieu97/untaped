"""Plan one recipe against one target directory without writing files."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from untaped.sdk import attribution, not_found, q
from untaped_recipe.application.files import read_existing_text_file
from untaped_recipe.application.ports import HookExecutorPort
from untaped_recipe.domain.paths import confined_path, safe_relative_path
from untaped_recipe.domain.plan import CONTENT_ERRORS, FileChange, TargetPlan
from untaped_recipe.domain.recipe import (
    CopyStep,
    InputSpec,
    RecipeFile,
    RemoveStep,
    TemplateStep,
    TransformStep,
    ValidateStep,
)
from untaped_recipe.domain.recipe import Step as RecipeStep
from untaped_recipe.domain.templates import render_field, render_template
from untaped_recipe.errors import HookFailedError, PathNotFoundError, RecipeError


class _TargetSkippedError(RecipeError):
    """Internal signal that a validate hook marked the target not applicable."""


class StepFailedError(RecipeError):
    """A step failed while planning: the cause's text and attribution, and which step.

    ``step`` names the step from the recipe as written (``step 2 (template
    templates/a.j2)``), never a rendered value, so it stays safe to show when
    the cause's text may carry a secret input.
    """

    def __init__(self, cause: Exception, *, step: str) -> None:
        super().__init__(str(cause), **attribution(cause))
        self.step = step


def step_label(index: int, step: RecipeStep) -> str:
    """``step N (KIND WHAT)``: a step as the recipe file declares it, unrendered."""
    if isinstance(step, TemplateStep):
        what = f" {step.template.as_posix()}"
    elif isinstance(step, CopyStep):
        what = f" {step.source.as_posix()}"
    elif isinstance(step, TransformStep | ValidateStep):
        what = f" with hook {q(step.hook)}"
    else:
        what = ""
    return f"step {index} ({step.type}{what})"


class ApplyRecipe:
    """Build an in-memory target plan."""

    def __init__(self, hook_executor: HookExecutorPort) -> None:
        self._hooks = hook_executor

    def __call__(
        self,
        *,
        recipe: RecipeFile,
        recipe_dir: Path,
        target: Path,
        inputs: dict[str, object],
        local_hook_project: Path | None = None,
    ) -> TargetPlan:
        """Plan every step for one target."""
        # Absolutize before any hook sees the target: a relative CLI path is
        # valid from the engine's cwd, but external hooks run in a pooled
        # worker with a different cwd, so a relative ``target`` (and the
        # per-step ``file`` derived from it) would resolve against the worker's
        # directory and silently read the wrong tree. Prepend cwd for relative
        # paths only; absolute paths (and their symlinks) are left untouched.
        if not target.is_absolute():
            target = Path.cwd() / target
        if not target.is_dir():
            raise ValueError(f"target is not a directory: {target}")
        buffer: dict[Path, str | None] = {}
        warnings: list[str] = []
        try:
            for index, step in enumerate(recipe.steps, start=1):
                try:
                    self._plan_step(
                        step,
                        recipe,
                        recipe_dir,
                        local_hook_project,
                        target,
                        inputs,
                        buffer,
                        warnings,
                    )
                except _TargetSkippedError:
                    raise
                except Exception as exc:
                    raise StepFailedError(exc, step=step_label(index, step)) from exc
        except _TargetSkippedError:
            # A validate hook reported the target not applicable: planning
            # stops, no changes are flushed, and the target is never counted
            # as a failure. Any warnings accumulated so far are retained.
            return TargetPlan(
                target=target,
                status="skipped",
                changes=(),
                warnings=tuple(warnings),
            )
        changes = tuple(self._changes(target, buffer))
        return TargetPlan(
            target=target,
            status="planned",
            changes=changes,
            warnings=tuple(warnings),
        )

    def _plan_step(
        self,
        step: RecipeStep,
        recipe: RecipeFile,
        recipe_dir: Path,
        local_hook_project: Path | None,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
        warnings: list[str],
    ) -> None:
        if isinstance(step, TemplateStep):
            self._plan_template(step, recipe, recipe_dir, target, inputs, buffer)
        elif isinstance(step, CopyStep):
            self._plan_copy(step, recipe, recipe_dir, target, inputs, buffer)
        elif isinstance(step, RemoveStep):
            self._plan_remove(step, recipe, target, inputs, buffer, warnings)
        elif isinstance(step, TransformStep):
            self._plan_transform(step, recipe, local_hook_project, target, inputs, buffer, warnings)
        elif isinstance(step, ValidateStep):
            self._plan_validate(step.hook, step.args, local_hook_project, target, inputs, warnings)
        else:
            raise ValueError(f"unsupported recipe step: {step!r}")

    def _plan_validate(
        self,
        hook: str,
        args: dict[str, object],
        local_hook_project: Path | None,
        target: Path,
        inputs: dict[str, object],
        warnings: list[str],
    ) -> None:
        execution = self._hooks.validate(
            hook,
            local_hook_project=local_hook_project,
            target=target,
            inputs=inputs,
            args=args,
        )
        warnings.extend(execution.warnings)
        verdict = execution.result
        if verdict.skipped:
            if verdict.message:
                warnings.append(verdict.message)
            raise _TargetSkippedError
        if verdict.failed:
            raise HookFailedError(verdict.message or f"validate hook {hook!r} failed")

    def _plan_template(
        self,
        step: TemplateStep,
        recipe: RecipeFile,
        recipe_dir: Path,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
    ) -> None:
        template = _render_path(step.template, specs=recipe.inputs, values=inputs, field="template")
        dest = _render_path(step.dest, specs=recipe.inputs, values=inputs, field="dest")
        source = confined_path(recipe_dir, template, field="template")
        if not source.is_file():
            raise PathNotFoundError(not_found("template", template))
        if step.if_absent and _destination_exists(dest, target, buffer):
            return
        buffer[dest] = render_template(
            source.read_text(encoding="utf-8", newline=""),
            inputs,
            unknown_tokens=step.unknown_tokens,
        )

    def _plan_copy(
        self,
        step: CopyStep,
        recipe: RecipeFile,
        recipe_dir: Path,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
    ) -> None:
        source_relative = _render_path(
            step.source, specs=recipe.inputs, values=inputs, field="source"
        )
        dest = _render_path(step.dest, specs=recipe.inputs, values=inputs, field="dest")
        source = confined_path(recipe_dir, source_relative, field="source")
        if not source.is_file():
            raise PathNotFoundError(not_found("copy source", source_relative))
        if step.if_absent and _destination_exists(dest, target, buffer):
            return
        buffer[dest] = source.read_text(encoding="utf-8", errors=CONTENT_ERRORS, newline="")

    def _plan_remove(
        self,
        step: RemoveStep,
        recipe: RecipeFile,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
        warnings: list[str],
    ) -> None:
        for relative in _step_files(step, recipe, target, inputs, warnings):
            path = confined_path(target, relative, field="file")
            if path.exists() or relative in buffer:
                buffer[relative] = None

    def _plan_transform(
        self,
        step: TransformStep,
        recipe: RecipeFile,
        local_hook_project: Path | None,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
        warnings: list[str],
    ) -> None:
        for relative in _step_files(step, recipe, target, inputs, warnings):
            self._plan_transform_file(
                step,
                relative,
                local_hook_project,
                target,
                inputs,
                buffer,
                warnings,
            )

    def _plan_transform_file(
        self,
        step: TransformStep,
        relative: Path,
        local_hook_project: Path | None,
        target: Path,
        inputs: dict[str, object],
        buffer: dict[Path, str | None],
        warnings: list[str],
    ) -> None:
        current = buffer.get(relative)
        path = confined_path(target, relative, field="file")
        if current is None:
            if relative in buffer:
                raise ValueError(f"cannot transform deleted file: {relative}")
            if not path.exists() and step.optional:
                warnings.append(f"optional transform skipped missing file: {relative}")
                return
            current = read_existing_text_file(
                path,
                missing=not_found("transform file", relative),
                not_file=f"transform path is not a file: {relative}",
                decode_error=_binary_error(relative),
            )
        execution = self._hooks.transform(
            step.hook,
            current,
            local_hook_project=local_hook_project,
            inputs=inputs,
            target=target,
            file=path,
            args=step.args,
        )
        warnings.extend(execution.warnings)
        buffer[relative] = execution.result

    def _changes(self, target: Path, buffer: dict[Path, str | None]) -> list[FileChange]:
        changes: list[FileChange] = []
        for relative, after in buffer.items():
            path = confined_path(target, relative, field="file")
            before = _read_before(path) if path.is_file() else None
            if before == after:
                continue
            changes.append(
                FileChange(target=target, relative_path=relative, before=before, after=after)
            )
        return changes


def _step_files(
    step: TransformStep | RemoveStep,
    recipe: RecipeFile,
    target: Path,
    inputs: dict[str, object],
    warnings: list[str],
) -> list[Path]:
    """Target-relative files a step acts on: its rendered file(s), or its glob matches."""
    if not step.globs:
        named = (step.file,) if step.file is not None else step.files
        return [
            _render_path(file, specs=recipe.inputs, values=inputs, field="file") for file in named
        ]
    globs = _render_path_patterns(step.globs, specs=recipe.inputs, values=inputs, field="globs")
    exclude = _render_path_patterns(
        step.exclude, specs=recipe.inputs, values=inputs, field="exclude"
    )
    matches = _expand_glob_files(target, globs, exclude, warnings)
    if not matches:
        warnings.append(f"globs matched no files: {', '.join(globs)}")
    return matches


def _destination_exists(
    relative: Path,
    target: Path,
    buffer: dict[Path, str | None],
) -> bool:
    if relative in buffer:
        return buffer[relative] is not None
    return confined_path(target, relative, field="dest").is_file()


def _render_path(
    value: Path,
    *,
    specs: Mapping[str, InputSpec],
    values: Mapping[str, object],
    field: str,
) -> Path:
    rendered = render_field(value.as_posix(), specs=specs, values=values, field=field)
    return safe_relative_path(Path(rendered), field=field)


def _render_path_patterns(
    patterns: tuple[str, ...],
    *,
    specs: Mapping[str, InputSpec],
    values: Mapping[str, object],
    field: str,
) -> tuple[str, ...]:
    return tuple(
        _render_path(Path(pattern), specs=specs, values=values, field=field).as_posix()
        for pattern in patterns
    )


def _expand_glob_files(
    target: Path,
    globs: tuple[str, ...],
    exclude: tuple[str, ...],
    warnings: list[str],
) -> list[Path]:
    matches: dict[str, Path] = {}
    for pattern in globs:
        for candidate in target.glob(pattern):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                relative = candidate.relative_to(target)
            except ValueError:
                continue
            # confined_path resolves the target root, so it is only a check
            # here: the relative path stays anchored to the unresolved target
            # (which may itself be a symlink, e.g. /tmp on macOS).
            try:
                confined_path(target, relative, field="file")
            except ValueError as exc:
                warnings.append(f"glob match skipped: {relative.as_posix()}: {exc}")
                continue
            relative_posix = relative.as_posix()
            if _is_excluded(relative_posix, exclude):
                continue
            matches[relative_posix] = relative
    return [matches[key] for key in sorted(matches)]


def _is_excluded(relative_posix: str, patterns: tuple[str, ...]) -> bool:
    # full_match keeps exclude in the same pattern language as globs
    # (`*` never crosses `/`; `**` does).
    path = PurePosixPath(relative_posix)
    return any(relative_posix == pattern or path.full_match(pattern) for pattern in patterns)


def _read_before(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors=CONTENT_ERRORS, newline="")


def _binary_error(relative: Path) -> str:
    return (
        f"file is not valid UTF-8: {relative.as_posix()} "
        "(binary files are unsupported; for globs, exclude: skips it)"
    )
