"""The setup screen's saves: check a connection, write it, and register this install.

Saving a connection checks before it writes: the form's values become a
:class:`~untaped.core.commands.setup_write.Candidate`, a Command token source
runs first with the real terminal, the plugin's online checks run against the
values inside a settings overlay, and only a pass (or ``Save anyway``) runs
the write, as a write command. Registering this install writes its reference
in the background. A quit asked for while a write runs ends the screen once
it finished (:func:`_after`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from rich.console import RenderableType
from rich.text import Text

from untaped.core.commands.register import Register
from untaped.core.commands.setup_connection import (
    anyway_buttons,
    candidate,
    connection_form,
    reset,
    with_buttons,
)
from untaped.core.commands.setup_screen_listing import _initial_status, _relisted
from untaped.core.commands.setup_screen_model import (
    INSTALL_ROW,
    NotSaved,
    Primed,
    Probed,
    Registered,
    Saved,
    SetupModel,
    SetupRun,
    _closed_focus,
    _error_text,
    _index,
    _on_buttons,
    _registrable,
    _result,
    _status,
    _with_pane,
    _without,
)
from untaped.core.commands.setup_sections import Listing, read_listing
from untaped.core.commands.setup_write import (
    Candidate,
    Checked,
    SecretChoice,
    Stranded,
    StrandedLogin,
    kept_stored,
    landed,
    overlay_values,
    stranded_logins,
    unanswered,
    write_candidate,
)
from untaped.core.config.use_cases import Note
from untaped.core.doctor_rows import online_probe_rows
from untaped.screen.components.buttons import Button, Buttons
from untaped.screen.components.draw import role_style
from untaped.screen.components.form import Form
from untaped.screen.core import Cmd, Frame, Quit, Submit
from untaped.sdk.errors import ConfigError, ErrorCategory, UntapedError
from untaped.sdk.network.auth import CommandToken, forget_token_command
from untaped.sdk.network.credentials import override_variable
from untaped.sdk.words import command_line, shown_path

if TYPE_CHECKING:
    from untaped.runtime.composed import ComposedPlugin


def _start(
    run: SetupRun, model: SetupModel, values: Mapping[str, object]
) -> tuple[SetupModel, list[Cmd]]:
    """The form passed its own validation: check the values before anything is written."""
    if model.phase != "idle":
        return model, []  # one check at a time: a save while one runs is ignored
    name = model.name
    plugin = run.services[name]
    del values  # the form itself holds them, each in its shape's field
    try:
        asked = candidate(plugin, model.current, model.forms[name], model.opened[name])
    except ConfigError as exc:
        field = exc.details.get("field")
        if isinstance(field, str):
            return _refuse(model, name, field, str(exc)), []
        return _fail(model, name, str(exc)), []

    kept = kept_stored(plugin, asked)
    check = model.check + 1

    def prime() -> object:
        # Runs with the real terminal; each secret is cached for the probe.
        for command in asked.commands:
            argv = list(command)
            forget_token_command(argv)  # every check runs the command, a retry included
            try:
                CommandToken(argv, setting=f"the {plugin.name} token command").get_secret_value()
            except ConfigError as exc:
                return Probed(name, (("fail", str(exc)),), check=check)
        for read in kept:  # a stored login is read by a command too, which may ask as well
            try:
                read()
            except UntapedError as exc:
                return Probed(name, (("fail", str(exc)),), check=check)
        return Primed(name, check)

    checking = replace(
        model,
        phase="probing",
        pending=asked,
        check=check,
        failed=_without(model.failed, name),
        rows=_status(model.rows, name, "checking"),
        forms={**model.forms, name: reset(model.forms[name].with_error(""))},
    )
    if asked.commands or kept:
        return checking, [Cmd(prime, suspend=True, name="prime")]
    return checking, [_probe(run, asked, check)]


def _primed(run: SetupRun, model: SetupModel, message: Primed) -> tuple[SetupModel, list[Cmd]]:
    asked = model.pending
    if not _answers(model, message.name, message.check) or asked is None:
        return model, []
    return model, [_probe(run, asked, message.check)]


def _answers(model: SetupModel, name: str, check: int) -> bool:
    """Whether a check's answer is for the check running now (not one cancelled since)."""
    asked = model.pending
    return (
        model.phase == "probing"
        and asked is not None
        and asked.name == name
        and check == model.check
    )


def cancel_check(model: SetupModel) -> tuple[SetupModel, list[Cmd]]:
    """Esc while a check runs: nothing is saved, and the form says so.

    The check itself cannot be stopped; its answer, when it comes, answers
    no check (:func:`_answers`).
    """
    asked = model.pending
    name = asked.name if asked is not None else model.name
    state = model.states.get(name)
    form = reset(model.forms[name].with_error("the check was cancelled; nothing was saved"))
    return replace(
        model,
        phase="idle",
        pending=None,
        rows=_status(model.rows, name, "" if state is None else _initial_status(state)),
        forms={**model.forms, name: form},
        selected=_index(model.rows, name),
        focus="form",  # where the message is, and the values to change or save again
    ), []


def _probe(run: SetupRun, asked: Candidate, check: int) -> Cmd:
    """The background check of ``asked``: the plugin's online checks over its values."""
    overlay = overlay_values(asked)
    result, name, profile = run.result, asked.name, asked.profile
    plugin = run.services[name]

    def probe() -> object:
        missing = unanswered(plugin, asked)
        lost = [_lost(secret, key) for secret, key in missing if secret.how == "keep"]
        if lost:
            # Nothing to check with: the online checks would skip, and read as a pass.
            return Probed(name, tuple(("fail", text) for text in lost), check=check)
        rows = online_probe_rows(result, profile, name, overlay)
        shadowed = _shadowed(plugin, asked)
        checked = tuple(
            (
                str(row["status"]),
                f"{row['detail']} ({shadowed})"
                if shadowed and row["status"] == "fail"
                else str(row["detail"]),
            )
            for row in rows
        )
        return Probed(name, checked, unchecked=bool(missing), check=check)

    return Cmd(probe, name="probe")


def _shadowed(plugin: ComposedPlugin, asked: Candidate) -> str:
    """What to say when a variable answered the check, not the secret the form holds.

    ``UNTAPED_<PLUGIN>__<NAME>`` wins over every other source, the form's
    included, so a rejected check may be about the variable's value.
    """
    for secret in asked.secrets:
        variable = override_variable(plugin.name, secret.name)
        if variable is not None and secret.how in ("store", "command"):
            noun = secret.name.replace("_", " ")
            return f"${variable} is set and was checked, not the {noun} given here"
    return ""


def _lost(secret: SecretChoice, key: str) -> str:
    """Why a kept secret cannot be kept: it is stored for the settings before this change."""
    noun = secret.name.replace("_", " ")
    where = f" for {key}" if key else ""
    return (
        f"no {noun} is stored{where}: the one kept is filed for the server settings as they "
        f"were, so enter it again"
    )


def _probed(run: SetupRun, model: SetupModel, message: Probed) -> tuple[SetupModel, list[Cmd]]:
    asked = model.pending
    name, rows = message.name, message.rows
    if not _answers(model, name, message.check) or asked is None:
        return model, []
    failing = [detail for status, detail in rows if status == "fail"]
    if not failing:
        checked: Checked = "passed"
        if not rows or message.unchecked:
            checked = "unchecked"
        elif any(status == "warn" for status, _ in rows):
            checked = "warned"  # the closing checklist prints what the check warns about
        return _save(run, model, replace(asked, checked=checked))
    form = model.forms[name].with_error(failing[0] or "the check failed")
    form = _on_buttons(with_buttons(form, anyway_buttons()))
    failed = replace(asked, checked="failed")
    return (
        replace(
            model,
            phase="idle",
            pending=failed,
            failed={**model.failed, name: failed},
            rows=_status(model.rows, name, "failed"),
            forms={**model.forms, name: form},
            selected=_index(model.rows, name),
            focus="form",
        ),
        [],
    )


def _pressed(run: SetupRun, model: SetupModel, button: str) -> tuple[SetupModel, list[Cmd]]:
    if button == "register":
        return register_install(model)
    if button == "save":
        return model, [Cmd.send(Submit())]
    if button == "save_anyway":
        asked = model.failed.get(model.name)
        if model.phase != "idle" or asked is None:
            return model, []
        return _save(run, model, asked)
    # Cancel: forget the failed check and go back to the section's rows.
    form = reset(model.forms[model.name].with_error(""))
    return replace(
        model,
        forms={**model.forms, model.name: form},
        failed=_without(model.failed, model.name),
        focus=_closed_focus(model),
    ), []


def _save(run: SetupRun, model: SetupModel, asked: Candidate) -> tuple[SetupModel, list[Cmd]]:
    name, profile = asked.name, asked.profile
    plugin, preflight, services = run.services[name], run.preflight, run.services
    # The profiles an earlier save of the base stranded are looked at again, from what
    # answered them first: this save may mend one, or change its key once more.
    known = {other: was for (other, each), (was, _) in model.stranded.items() if each == name}

    def save() -> object:
        wrote: list[Note] = []
        stranded = stranded_logins(asked, known)
        try:
            notes = write_candidate(plugin, asked, preflight, wrote)
        except Exception as exc:  # shown on the form, as any failed command is
            conflict = isinstance(exc, ConfigError) and exc.category is ErrorCategory.CONFLICT
            listing = _listing(profile, services)
            now = None if listing is None else listing.states.get(name)
            written = () if now is None else landed(asked, now)
            error = _error_text(exc)
            return NotSaved(name, error, conflict, listing, written, tuple(wrote), stranded())
        return Saved(name, profile, tuple(notes), _listing(profile, services), stranded())

    return (
        replace(
            model,
            phase="saving",
            pending=asked,
            failed=_without(model.failed, name),
            rows=_status(model.rows, name, "saving"),
        ),
        [Cmd(save, write=True, name="save")],
    )


#: A saved service's status, by what its check said.
_SAVED_AS: dict[Checked, str] = {
    "passed": "ok",
    "warned": "saved, check warned",
    "unchecked": "saved",
    "failed": "saved, check failed",
}


def _saved(run: SetupRun, model: SetupModel, message: Saved) -> tuple[SetupModel, list[Cmd]]:
    asked = model.pending
    if model.phase != "saving" or asked is None or asked.name != message.name:
        return model, []
    name = message.name
    status = _SAVED_AS[asked.checked]
    done = replace(model, phase="idle", rows=_status(model.rows, name, status))
    if message.listing is not None:
        done = _relisted(run, done, message.listing)
    state = done.states[name]
    done = replace(
        done,
        pending=None,
        failed=_without(model.failed, name),
        forms={
            **done.forms,
            name: connection_form(run.services[name], state, run.store, no_store=run.no_store),
        },
        opened={**done.opened, name: state},
        saved=(*model.saved, (message.profile, name)),
        notes=_noted(model.notes, message.notes),
        stranded=_stranded(model, name, message.stranded),
        # Out of the saved form, back to its rows; a cursor that moved on while the save
        # ran stays where it is (this install has no rows to be in).
        focus="section" if model.name == name and model.focus == "form" else model.focus,
    )
    return _after(done)


def _not_saved(run: SetupRun, model: SetupModel, message: NotSaved) -> tuple[SetupModel, list[Cmd]]:
    """A save failed: the form keeps what the user typed, now compared with the profile.

    A conflict wrote nothing: the form opens again on what the profile
    holds now. Otherwise the settings the save wrote before failing are
    what the form opened on now, so a retry neither refuses them as
    changed nor writes them twice; any other still expects what it did.
    What it wrote stays written, so the closing lines say it.
    """
    asked = model.pending
    if model.phase != "saving" or asked is None or asked.name != message.name:
        return model, []
    name = message.name
    done = model if message.listing is None else _relisted(run, model, message.listing)
    fresh = done.states.get(name)
    if fresh is not None and message.conflict:
        form = connection_form(run.services[name], fresh, run.store, no_store=run.no_store)
        opened = fresh
        done = replace(done, forms={**done.forms, name: form})
    elif fresh is not None:
        keys = message.written
        opened = model.opened[name]
        values = {**opened.values, **{key: fresh.values.get(key) for key in keys}}
        own = {**opened.own, **{key: fresh.own.get(key) for key in keys}}
        opened = replace(opened, values=values, own=own)
    else:
        opened = model.opened[name]
    stranded = _stranded(model, name, message.stranded)
    done = replace(done, opened={**done.opened, name: opened}, stranded=stranded)
    if message.wrote:
        unfinished = (*done.unfinished, (asked.profile, name))
        done = replace(done, notes=_noted(done.notes, message.wrote), unfinished=unfinished)
    return _save_failed(done, asked, message.error)


def _failed(model: SetupModel, error: BaseException) -> tuple[SetupModel, list[Cmd]]:
    text = _error_text(error)
    if model.phase == "registering":
        form = model.forms[INSTALL_ROW].with_error(f"could not register this install: {text}")
        refused: Note = ("warning", f"could not register this install: {text}")
        failed = replace(
            model,
            phase="idle",
            rows=_status(model.rows, INSTALL_ROW, "not registered"),
            forms={**model.forms, INSTALL_ROW: form},
            notes=(*model.notes, refused),  # printed at exit, wherever the cursor went
        )
        return _after(failed)
    if model.phase == "loading":
        return replace(model, phase="idle", profile=model.profile.with_error(text)), []
    if model.phase in ("opening", "writing"):
        pane = model.pane
        stopped = replace(model, phase="idle")
        if pane is not None:
            stopped = _with_pane(stopped, model.name, pane.with_error(text))
        return _after(stopped)
    asked = model.pending
    if model.phase not in ("probing", "saving") or asked is None:
        return model, []
    return _save_failed(model, asked, text)


def _save_failed(model: SetupModel, asked: Candidate, text: str) -> tuple[SetupModel, list[Cmd]]:
    """The check or the save of ``asked`` failed with ``text``: show it on its form."""
    wrote = model.phase == "saving"
    failed = replace(_fail(model, asked.name, text), phase="idle", pending=None)
    if wrote and model.leaving is not None:
        note: Note = ("warning", f"could not save {asked.name}: {text}")
        failed = replace(failed, notes=(*failed.notes, note))
    return _after(failed)


def _refuse(model: SetupModel, name: str, key: str, text: str) -> SetupModel:
    """The form refused the value of its field ``key``: show why there, and focus it."""
    failed = _fail(model, name, "")
    form = failed.forms[name]
    slot = next(index for index, (each, _) in enumerate(form.fields) if each == key)
    fields = tuple(
        (each, field.with_error(text) if index == slot else field)
        for index, (each, field) in enumerate(form.fields)
    )
    refused = replace(form, fields=fields, focus=slot)
    return replace(failed, forms={**failed.forms, name: refused})


def _fail(model: SetupModel, name: str, text: str) -> SetupModel:
    form = _on_buttons(reset(model.forms[name].with_error(text)))
    return replace(
        model,
        failed=_without(model.failed, name),
        rows=_status(model.rows, name, "failed"),
        forms={**model.forms, name: form},
        selected=_index(model.rows, name),
        focus="form",
    )


def _stranded(
    model: SetupModel, name: str, found: Stranded
) -> dict[tuple[str, str], StrandedLogin]:
    """``model.stranded`` after a write of plugin ``name`` that found these profiles stranded.

    The write looked again at every profile an earlier one had stranded for
    this plugin, so ``found`` replaces them all: one it mended is gone.
    """
    kept = {key: each for key, each in model.stranded.items() if key[1] != name}
    return {**kept, **{(profile, name): each for profile, each in found.items()}}


def _noted(notes: tuple[Note, ...], more: tuple[Note, ...]) -> tuple[Note, ...]:
    """``notes`` and each of ``more`` not among them: a retried save says nothing twice."""
    return (*notes, *(note for note in dict.fromkeys(more) if note not in notes))


def _after(model: SetupModel) -> tuple[SetupModel, list[Cmd]]:
    """A write is over: end the screen now if a quit was waiting for it."""
    if model.leaving is None:
        return model, []
    return model, [Cmd.send(Quit(_result(model, interrupted=model.leaving == "interrupt")))]


# --- this install ---------------------------------------------------------


def register_install(model: SetupModel) -> tuple[SetupModel, list[Cmd]]:
    """``Register`` pressed on this install's row: write its reference in the background."""
    if not _registrable(model):
        return model, []
    registering = replace(
        model,
        phase="registering",
        rows=_status(model.rows, INSTALL_ROW, "registering"),
        forms={**model.forms, INSTALL_ROW: model.forms[INSTALL_ROW].with_error("")},
    )
    return registering, [Cmd(_installed, write=True, name="register")]


def _registered(model: SetupModel, text: str) -> tuple[SetupModel, list[Cmd]]:
    if model.phase != "registering":
        return model, []
    note: Note = ("success", text)
    done = replace(
        model,
        phase="idle",
        rows=_status(model.rows, INSTALL_ROW, "registered"),
        forms={**model.forms, INSTALL_ROW: _install_form()},
        notes=(*model.notes, note),
        registered=True,
        focus="list",
    )
    return _after(done)


def _installed() -> object:
    """Register this install, in the background; what it wrote."""
    from untaped.sdk.storage._refs import (  # noqa: PLC0415 - off the startup path
        register_this_install,
    )

    ref, _changed = register_this_install()
    held = ", ".join(target.describe() for target in ref.targets) or "no stores"
    return Registered(f"registered this install, {ref.describe()} ({held})")


def _install_form() -> Form:
    """This install's form: what registering does, and ``Register`` while it is not."""
    from untaped.sdk.storage._refs import environment, install_state, this_install  # noqa: PLC0415

    state, ref, env = install_state(), this_install(), environment()
    if state == "source tree" or env is None:
        text = "This untaped runs from a source tree: only an installed untaped can be registered."
        return Form((("about", _Note(text)),))
    if state == "registered" and ref is not None:
        text = (
            f"Registered: {ref.describe()}. Its runs delete the caches that only older "
            f"versions of untaped used. `{command_line(Register.spelled('--remove'))}` "
            "takes it back."
        )
        return Form((("about", _Note(text)),))
    text = (
        f"Optional. Register {shown_path(env)} and its runs delete the caches that only "
        "older versions of untaped used; nothing else depends on it "
        f"(`{command_line(Register.spelled())}`)."
    )
    buttons = Buttons((Button("register", "Register", "primary"),))
    return Form((("about", _Note(text)), ("buttons", buttons)), focus=1)


@dataclass(frozen=True)
class _Note:
    """A form's line of muted text: no value, never focused for input, never in error."""

    text: str
    error: str = ""

    @property
    def value(self) -> str:
        return ""

    def update(self, message: object) -> tuple[_Note, list[Cmd]]:
        return self, []

    def view(
        self, frame: Frame, *, focused: bool = False, width: int | None = None
    ) -> RenderableType:
        return Text(self.text, style=role_style(frame, "screen.muted"))

    def with_error(self, text: str) -> _Note:
        return self

    def validate(self) -> str:
        return ""


def _listing(profile: str, services: Mapping[str, ComposedPlugin]) -> Listing | None:
    """What ``profile`` shows now, or ``None`` when the config cannot be read."""
    try:
        return read_listing(profile, services)
    except ConfigError:
        return None
