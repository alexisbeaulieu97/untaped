"""Where each input's value comes from: the given mappings, the default, then an answer.

:func:`resolve` holds the one precedence and the one refusal every consumer
shares; :func:`terminal_ask` is the answer a command's terminal gives, asked
again while it doesn't convert, or ``None`` when nothing may be asked.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from untaped.sdk import Diagnostics, UsageError, experimental
from untaped_values._spelling import spelling
from untaped_values.errors import InputError
from untaped_values.inputs import Input, coerce
from untaped_values.ports import Ask

if TYPE_CHECKING:
    from untaped.sdk import Terminal
    from untaped_values.options import Vars

_diag = Diagnostics()

#: Types a person can't answer at a prompt: given by flag or file, or reported missing.
_UNASKED = frozenset({"dict"})


@experimental
@dataclass(frozen=True)
class Resolved:
    """The values found, the required inputs still without one, and those asked for."""

    values: dict[str, object]
    #: Every required input that has no value, in declaration order; nothing was asked.
    missing: tuple[str, ...] = ()
    #: The inputs whose value came from an answer.
    asked: tuple[str, ...] = ()


@experimental
def resolve[S: Input](
    specs: Mapping[str, S],
    given: Sequence[Mapping[str, object]],
    *,
    known: Iterable[str] = (),
    ask: Ask | None = None,
    label: str = "",
) -> Resolved:
    """Each input's value: the first ``given`` mapping that names it, its default, else an answer.

    ``given`` is in precedence order (flags, then files, then configuration,
    as the caller has them). A name in ``given`` that neither ``specs`` nor
    ``known`` (names other files in the same run declare) declares is
    refused as a usage error (exit 2): the run named something nothing
    reads. Every input in ``specs`` must end with a value: a consumer whose
    file can leave one unset leaves it out of ``specs``.

    When a required input has no value, ``ask`` answers it (``label`` says
    for what, such as a target). Nothing is asked when ``ask`` is ``None`` or
    one of them can't be asked (a ``dict``): ``missing`` then names every
    one at once, and the caller says how to give them.
    """
    declared = {*specs, *known}
    for mapping in given:
        unknown = sorted(set(mapping) - declared)
        if unknown:
            names = ", ".join(unknown)
            listed = ", ".join(sorted(declared)) or "(none)"
            word = "input" if len(unknown) == 1 else "inputs"
            raise UsageError(f"unknown {word}: {names}; declared: {listed}")
    values: dict[str, object] = {}
    pending: list[str] = []
    for name, spec in specs.items():
        source = next((mapping for mapping in given if name in mapping), None)
        if source is not None:
            _warn_lost_spelling(name, spec, source[name])
            values[name] = coerce(spec, source[name], name=name)
        elif spec.default is not None:
            values[name] = coerce(spec, spec.default, name=name)
        else:
            pending.append(name)
    if not pending:
        return Resolved(values)
    if ask is None or any(specs[name].type in _UNASKED for name in pending):
        return Resolved(values, missing=tuple(pending))
    for name in pending:
        values[name] = coerce(specs[name], ask(name, specs[name], label=label), name=name)
    return Resolved(values, asked=tuple(pending))


def _warn_lost_spelling(name: str, spec: Input, value: object) -> None:
    """Warn when a text input was given a number or boolean whose spelling is gone.

    A YAML file's numbers keep their spelling (``read_spelled``); a boolean
    (``yes`` read as ``True``) or a number from anywhere else does not. A
    secret's value is never repeated.
    """
    if spec.type not in ("str", "string") or spelling(value) is not None:
        return
    if isinstance(value, bool):
        kind = "boolean"
    elif isinstance(value, float):
        kind = "number"
    else:
        return
    given = f"a {kind}" if spec.secret else f"the {kind} {value}"
    _diag.warning(
        f"input {name!r} is text but was given {given}; quote the value where it is set "
        "to keep its spelling"
    )


@experimental
def terminal_ask(terminal: Terminal, vars: Vars) -> Ask | None:
    """Ask at ``terminal``, again while the answer doesn't convert; ``None`` when nothing may ask.

    ``None`` when the run can't prompt (no terminal on stdin) or
    ``--non-interactive`` was given. The prompt reads ``NAME for LABEL
    (description)``: hidden for a secret, a pick for a choice, a yes or no
    for a ``bool``, text for the rest (a ``list`` is answered as
    comma-separated text). An answer that doesn't convert to the input's type
    is said in a warning, which never repeats it, and the question is asked
    again, so one slip doesn't end the run.
    """
    if vars.non_interactive or not terminal.can_prompt:
        return None

    def ask(name: str, spec: Input, *, label: str) -> object:
        message = name if not label else f"{name} for {label}"
        notes = [spec.description] if spec.description else []
        if spec.type == "list":
            notes.append("comma-separated")
        if notes:
            message = f"{message} ({'; '.join(notes)})"
        while True:
            answer = _answer(terminal, message, spec)
            try:
                coerce(spec, answer, name=name)
            except InputError as exc:
                _diag.warning(str(exc))
            else:
                return answer

    return ask


def _answer(terminal: Terminal, message: str, spec: Input) -> object:
    """One answer to ``message``, from the prompt that fits ``spec``."""
    if spec.secret:
        return terminal.secret(message)
    if spec.type == "choice":
        from untaped.sdk.prompt import PromptChoice  # noqa: PLC0415 - only when asked

        options = [PromptChoice(value=choice, label=str(choice)) for choice in spec.choices]
        return terminal.select(message, options)
    if spec.type == "bool":
        return terminal.confirm(message)
    return terminal.text(message)
