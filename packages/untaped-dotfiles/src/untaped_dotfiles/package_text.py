"""A package in full as lines of text: what ``show SELECTOR`` prints and ``show``'s screen
draws in its right pane, so the two always say the same.

The lines read a :class:`~untaped_dotfiles.records.PackageDetail`: its
description, its policy and whose choice it is, its inputs (a secret's value
never shows), then each item, on or off, with a line per file (how it is
placed, its target, its state here), per step (what it checks and runs, with
the plain inputs answered here filled in) and per working copy.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from untaped_dotfiles.policy import Policy
from untaped_dotfiles.records import ItemDetail, PackageDetail
from untaped_dotfiles.steps import describe, shown_text

type Role = Literal["value", "muted", "error"]


@dataclass(frozen=True)
class Line:
    """One line of a package in full, and how it reads: a value, a detail under it, or a
    failure."""

    text: str
    role: Role = "value"


def package_lines(
    detail: PackageDetail,
    *,
    mark: Callable[[bool], str],
    mask: str,
    refused: str | None = None,
) -> list[Line]:
    """``detail`` as lines; ``mark`` shows whether an item is on, ``mask`` stands for a
    secret's value, and ``refused`` says why the package can't be turned on here (default:
    its ``excluded``)."""
    lines: list[Line] = []
    if detail.description:
        lines.append(Line(detail.description))
    if detail.error is not None:
        lines.append(Line(f"doesn't load: {detail.error.message}", "error"))
        return lines
    lines.append(Line(f"policy   {policy_text(detail)}"))
    why = refused if refused is not None else detail.excluded
    if why is not None:
        lines.append(Line(f"not here: {why}", "muted"))
    values: dict[str, object] = {}
    for spec in detail.inputs:
        if spec.secret:
            shown = f"{mask} (secret)"
        elif spec.value is None:
            shown = "(no value)"
        else:
            values[spec.name] = spec.value
            shown = value_text(spec.value)
        lines.append(Line(f"input    {spec.name}  {shown}"))
    for item in detail.items:
        lines.extend(_item_lines(item, mark, values))
    return lines


def _item_lines(
    item: ItemDetail, mark: Callable[[bool], str], values: Mapping[str, object]
) -> list[Line]:
    excluded = f"  (not here: {item.excluded})" if item.excluded is not None else ""
    lines = [Line(f"{mark(item.enabled)} {item.name}{excluded}")]
    for file in item.files:
        mode = file.placed_as or file.mode
        target = shown_text(file.target, values)
        state = file.excluded or file.state or ""
        lines.append(Line(f"    {mode:<6}{target}  {state}".rstrip(), "muted"))
    for step in item.steps:
        lines.append(Line(f"    step  {step.name}: {describe(step, values)}", "muted"))
    for repo in item.repos:
        lines.append(Line(f"    repo  {repo.url} into {shown_text(repo.target, values)}", "muted"))
    return lines


def policy_text(detail: PackageDetail) -> str:
    """The package's policy here and whose choice it is; ``off`` with the author's
    suggestion while it is off."""
    author = detail.suggested or Policy.MANUAL
    if not detail.on:
        return f"off  (the author suggests {author})"
    if detail.chosen and detail.policy is not None:
        return f"{detail.policy}  (this machine's; steps follow it)"
    return f"{author}  (the author's; steps: manual)"


def value_text(value: object) -> str:
    """An input's value as a person reads it: ``true``, a list joined with commas."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return ", ".join(value_text(v) for v in value)
    return str(value)
