"""Root ``untaped auth …`` command group: the credentials plugins declare.

``auth login`` files a secret for a declared
:class:`~untaped.sdk.network.credentials.Credential` and the key it is for (this run's
server), in this machine's password store or as a command that prints it;
``auth list`` shows every stored one; ``auth forget`` deletes one;
``auth status`` says, for this run, which source answers each credential,
without reading anything. Secrets are read from a hidden prompt or stdin,
never from an argument.

What a user reads (help, messages) keeps to one noun per thing: the
secret is a *token*, what ``auth list`` shows is a *stored login*, and
where a token is kept is a *password store*. A *credential* is what a
plugin declares.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from untaped.core.commands.doctor import Check, run_line
from untaped.core.commands.records import (
    CredentialOutcome,
    StoredCredential,
    TokenSource,
)
from untaped.core.commands.setup import Plan
from untaped.core.settings import CoreSettings
from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import (
    DEFAULT_PROFILE,
    check_defined,
    fix_target,
    named_profiles,
    pick_option,
    picked_names,
    selected_profile,
)
from untaped.runtime.registry import CompositionResult, settings_model
from untaped.runtime.run_output import Diagnostics
from untaped.runtime.settings import load_settings_section
from untaped.sdk._confirm import Confirm
from untaped.sdk._output import Output
from untaped.sdk._stdin import read_stdin_line
from untaped.sdk._ui import Ui, build_terminal
from untaped.sdk.errors import ConfigError, UsageError, first_validation_error
from untaped.sdk.fields import Positional
from untaped.sdk.network._credential_store import (
    INDEX,
    CredentialRow,
    find_row,
    ids_by_prefix,
    ready_store,
    rows,
    store_token,
)
from untaped.sdk.network._token_store import (
    StoreName,
    usable_stores,
)
from untaped.sdk.network.auth import missing_program
from untaped.sdk.network.credentials import (
    SHORT_ID,
    Credential,
    CredentialKey,
    credential_key,
    describe_key,
    folder_chose,
    held_by_settings,
    override_variable,
)
from untaped.sdk.plugin import Command, Group
from untaped.sdk.prompt.prompts import PromptChoice
from untaped.sdk.words import command_argv, command_line, run_hint

_diag = Diagnostics()


# --------------------------------------------------------------------------- #
# Declared credentials: login, list, forget, status
# --------------------------------------------------------------------------- #


#: Why a credential has no key while its plugin's settings are unset.
_NOT_SET_UP = "not set up"


@dataclass(frozen=True)
class _Target:
    """One declared credential and the key this run (or the command line) resolves it to."""

    credential: Credential[Any]
    key: CredentialKey | None
    """``None`` while the settings that hold it are unset."""
    problem: str | None = None
    """Why there is no key: the settings are unset or invalid."""

    @property
    def plugin(self) -> str:
        return self.credential.plugin

    def menu_label(self) -> str:
        """``PLUGIN token  url=https://… (stored 9b07e4)``."""
        where = describe_key(self.key) if self.key is not None else self.problem or "no key"
        answer = None if self.key is None else self.credential.answer(self.key)
        state = f" ({answer.source})" if answer is not None else ""
        return f"{self.credential.label}  {where}{state}"


def _declared(result: CompositionResult) -> list[Credential[Any]]:
    return [each for plugin in result.plugins for each in plugin.credentials]


def _settings_model(result: CompositionResult, plugin: str) -> type[BaseModel] | None:
    found = next((each for each in result.plugins if each.name == plugin), None)
    return None if found is None else settings_model(found)


def _run_target(result: CompositionResult, credential: Credential[Any]) -> _Target:
    """``credential`` with the key its section's settings give this run."""
    model = _settings_model(result, credential.plugin)
    if not held_by_settings(credential, model):
        return _Target(credential, None, problem="key given on the command line")
    try:
        settings = load_settings_section(credential.plugin)
    except ConfigError as exc:
        return _Target(credential, None, problem=str(exc))
    key = credential_key(credential, settings)
    return _Target(credential, key, problem=None if key is not None else _NOT_SET_UP)


def _choose(
    result: CompositionResult,
    plugin: str | None,
    name: str | None,
    *,
    command: type[Command[CoreSettings]],
) -> Credential[Any]:
    """The credential ``plugin`` and ``name`` name, or one picked from a menu on a terminal.

    Off a terminal the plugin is required, and so is the name when the
    plugin declares several (exit 2, listing the choices), so nothing waits
    for input.
    """
    declared = _declared(result)
    if not declared:
        raise UsageError("no installed plugin declares a credential")
    choices = declared
    if plugin is not None:
        choices = [each for each in declared if each.plugin == plugin]
        if not choices:
            from untaped.sdk._near import did_you_mean, near  # noqa: PLC0415 - errors only

            plugins = sorted({each.plugin for each in declared})
            like = near(plugin, plugins)
            guess = f" {did_you_mean(like)}" if like else ""
            raise UsageError(
                f"{plugin} declares no credential;{guess} plugins that do: {', '.join(plugins)}"
            )
        if name is not None:
            found = next((each for each in choices if each.name == name), None)
            if found is None:
                known = ", ".join(each.name for each in choices)
                raise UsageError(f"{plugin} has no credential {name!r}; it declares: {known}")
            return found
        if len(choices) == 1:
            return choices[0]
    ui = build_terminal(strict=False)
    if not ui.can_prompt:
        listed = ", ".join(each.login_args for each in choices)
        what = "a plugin" if plugin is None else "a credential name"
        raise UsageError(
            f"name {what} when not at a terminal; choices: {listed}",
            hint=run_hint(command.spelled(choices[0].login_args)),
        )
    targets = [_run_target(result, each) for each in choices]
    with ui.terminal():
        return ui.select(
            "Which credential?",
            [PromptChoice(each.credential, each.menu_label()) for each in targets],
        )


def _key(
    result: CompositionResult, credential: Credential[Any], fields: dict[str, str]
) -> CredentialKey:
    """The key to log in or forget: this run's from settings, or built from ``--key``s."""
    model = _settings_model(result, credential.plugin)
    if held_by_settings(credential, model):
        if fields:
            raise UsageError(
                f"{credential.label}'s key comes from {credential.plugin}'s settings, "
                "not from --key; pick another profile to use another server"
            )
        target = _run_target(result, credential)
        if target.key is None:
            plan = Plan.spelled("--only", credential.plugin)
            # "not set up" is the sentence itself; any other problem is its reason.
            reason = "" if target.problem == _NOT_SET_UP else f" ({target.problem})"
            raise ConfigError(
                f"{credential.plugin} is not set up, so there is no server to file "
                f"its {credential.name} for{reason}",
                # The bare plan is the base's: name the profile this run's pick writes to.
                hint=run_hint(run_line(command_argv(plan, profile=fix_target()))),
            )
        return target.key
    try:
        key: CredentialKey = credential.key.model_validate(fields)
    except ValidationError as exc:
        names = " ".join(
            f"--key {name.replace('_', '-')}=…" for name in credential.key.model_fields
        )
        raise UsageError(
            f"{credential.label} needs {names}: {first_validation_error(exc)}"
        ) from exc
    return key


def _refuse_folder(credential: Credential[Any], key: CredentialKey, what: str) -> None:
    refused = credential.refusal(key, what)
    if refused is not None:
        raise refused


def _login(
    result: CompositionResult,
    plugin: str | None,
    name: str | None,
    *,
    token_command: str | None,
    store: StoreName | None,
    fields: dict[str, str],
) -> CredentialOutcome:
    credential = _choose(result, plugin, name, command=Login)
    key = _key(result, credential, fields)
    _refuse_folder(credential, key, "logging in")
    _diag.info(f"{credential.label} for {describe_key(key)}")
    missing: str | None = None
    if token_command is not None:
        argv = _split_command(token_command)
        where = credential.store(key, command=argv)
        missing = missing_program(argv, setting="--token-command")
    else:
        chosen = ready_store(credential, store)
        ui = build_terminal(strict=False)
        token = (
            _prompt_token(ui, credential.label)
            if ui.can_prompt
            else read_stdin_line("token").strip()
        )
        where = store_token(credential, key, token, store=chosen)
    ident = credential.id(key)
    _diag.success(f"stored the {credential.label} for {describe_key(key)}: {where}")
    if missing is not None:
        _diag.warning(missing)
    _name_outranked(credential)
    _diag.hint(f"{run_hint(_check_line())} to check it")  # nothing here asked the server
    return CredentialOutcome(
        plugin=credential.plugin,
        name=credential.name,
        key=describe_key(key),
        id=ident[:SHORT_ID],
        store=where,
        action="stored",
    )


def _check_line() -> str:
    """The ``doctor --online`` line that reads what this run reads, its whole pick included."""
    pick = pick_option()
    argv = command_argv(Check.spelled("--online"), profile=pick[1] if pick else DEFAULT_PROFILE)
    return run_line(argv)


def _split_command(text: str) -> list[str]:
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        raise UsageError(f"--token-command is not a valid command line: {exc}") from exc
    if not argv:
        raise UsageError("--token-command is empty")
    return argv


def _name_outranked(credential: Credential[Any]) -> None:
    """Say which sources the stored login now beats, and which one still beats it."""
    variable = override_variable(credential.plugin, credential.name)
    if variable is not None:
        _diag.warning(f"${variable} is set and wins over this login until you unset it")
    found = next((each for each in credential.env if os.environ.get(each, "").strip()), None)
    if found is not None:
        _diag.info(f"this login now wins over ${found}")


def _forget(
    result: CompositionResult,
    plugin: str | None,
    name: str | None,
    *,
    ident: str | None,
    fields: dict[str, str],
    confirm: Confirm,
) -> CredentialOutcome | None:
    ui = build_terminal(strict=False)
    if ident is not None:
        if plugin is not None or fields:
            raise UsageError(
                "--id names the stored login on its own; leave out the plugin and --key"
            )
        ident = _id_by_prefix(ident)
        try:
            row = INDEX.get(ident)
        except ConfigError:  # a damaged row: forget the row, its entry is unknown
            return _forget_damaged(ident, confirm)
        assert row is not None  # its id was just listed
        key_text = _row_key(row)
    elif plugin is None and not fields and ui.can_prompt:
        picked = _pick_stored(result, ui)
        if picked is None:
            return None
        row, key_text = picked, _row_key(picked)
    else:
        if plugin is None and not ui.can_prompt:
            raise UsageError(
                "name a plugin or --id when not at a terminal",
                hint=run_hint(List.spelled()),
            )
        credential = _choose(result, plugin, name, command=Forget)
        key = _key(result, credential, fields)
        key_text = describe_key(key)
        found = find_row(credential.id(key))
        if found is None:
            _diag.info(f"no stored {credential.label} for {key_text}")
            return CredentialOutcome(
                plugin=credential.plugin,
                name=credential.name,
                key=key_text,
                id=credential.id(key)[:SHORT_ID],
                store=None,
                action="unchanged",
            )
        row = found
    outcome = CredentialOutcome(
        plugin=row.plugin,
        name=row.name,
        key=key_text,
        id=row.short,
        store=row.where(),
        action="planned",
    )
    if not confirm(f"Forget the stored {row.plugin} {row.name} for {key_text} ({row.where()})?"):
        return outcome
    _forget_row(row)
    return outcome.model_copy(update={"action": "deleted"})


def _pick_stored(result: CompositionResult, ui: Ui) -> CredentialRow | None:
    """The stored login picked from a menu of every one, as ``auth list`` shows them.

    What there is to forget, whichever profile names it, not what this run
    could log in to; the rows this run reads say so, and the cursor starts
    on the first of them. ``None``, said in a line, when nothing is stored.
    """
    stored = rows()
    if not stored:
        _diag.info(_NOTHING_STORED)
        return None
    used = _used_by_this_run(result)
    choices = [
        PromptChoice(row, _stored_label(row, used=row.id in used), row.where()) for row in stored
    ]
    with ui.terminal():
        return ui.select(
            "Forget which stored login?",
            choices,
            default=next((row for row in stored if row.id in used), None),
        )


def _stored_label(row: CredentialRow, *, used: bool) -> str:
    """``9b07e4  github token  url=https://…``, saying so when this run reads it.

    The mark comes before the key, which is the part a narrow menu cuts.
    """
    mark = " (used by this run)" if used else ""
    return f"{row.short}  {row.plugin} {row.name.replace('_', ' ')}{mark}  {_row_key(row)}"


def _used_by_this_run(result: CompositionResult) -> set[str]:
    """The ids of the stored logins that answer a declared credential for this run."""
    used: set[str] = set()
    for credential in _declared(result):
        key = _run_target(result, credential).key
        answer = None if key is None else credential.answer(key)
        if answer is not None and answer.row is not None:
            used.add(answer.row)
    return used


def _forget_row(row: CredentialRow) -> None:
    from untaped.sdk.network._credential_store import filed_here, forget_row  # noqa: PLC0415

    deleted = filed_here(row)  # else forget_row keeps the entry and warns
    forget_row(row.id)
    forgot = f"forgot {row.plugin} {row.name} ({row.short})"
    if row.backend == "command":
        # Nothing of a command is deleted: untaped only stops running it.
        program = row.where().partition(": ")[2]
        _diag.success(f"{forgot}: untaped no longer runs `{program}` for it")
    else:
        _diag.success(f"{forgot} and deleted {row.where()}" if deleted else forgot)
    _diag.info("nothing was revoked on the server")


def _id_by_prefix(prefix: str) -> str:
    found = ids_by_prefix(prefix)
    if not found:
        raise UsageError(f"no stored login has id {prefix!r}", hint=run_hint(List.spelled()))
    if len(found) > 1:
        listed = ", ".join(ident[: SHORT_ID + 4] for ident in found)
        raise UsageError(f"id {prefix!r} matches several stored logins: {listed}")
    return found[0]


def _forget_damaged(ident: str, confirm: Confirm) -> CredentialOutcome:
    """Forget the damaged row ``ident``: the row only, as what it points at can't be read."""
    outcome = CredentialOutcome(
        plugin="unknown",
        name="unknown",
        key="(a damaged row)",
        id=ident[:SHORT_ID],
        store=None,
        action="planned",
    )
    if not confirm(f"Forget the damaged stored login {ident[:SHORT_ID]}?"):
        return outcome
    INDEX.delete(ident)
    _diag.success(f"forgot the damaged stored login {ident[:SHORT_ID]}")
    _diag.info(
        "its password store entry, if it had one, was not deleted; "
        "nothing was revoked on the server"
    )
    return outcome.model_copy(update={"action": "deleted"})


def _row_key(row: CredentialRow) -> str:
    """The key as the row's label shows it (defaulted URLs too), else its stored fields."""
    prefix = f"{row.plugin} {row.name.replace('_', ' ')} "
    if row.label.startswith(prefix):
        return row.label.removeprefix(prefix)
    return " ".join(f"{name}={value}" for name, value in row.key.items()) or "(no key fields)"


_NOTHING_STORED = "no stored logins"


def _list() -> list[StoredCredential]:
    listed = [
        StoredCredential(
            id=row.short,
            plugin=row.plugin,
            name=row.name,
            key=_row_key(row),
            backend=row.backend,
            where=row.where(),
        )
        for row in rows()
    ]
    return listed


def _status(result: CompositionResult) -> list[TokenSource]:
    # A pick the home doesn't define is the run's error (exit 1), not each row's problem.
    check_defined(picked_names(), named_profiles(read_config_dict()))
    profile = selected_profile()
    found: list[TokenSource] = []
    for credential in _declared(result):
        target = _run_target(result, credential)
        found.append(_status_row(target, profile))
    stores = ", ".join(store.name for store in usable_stores()) or "none"
    _diag.info(f"password stores usable here: {stores}")
    return found


def _status_row(target: _Target, profile: str) -> TokenSource:
    credential, key = target.credential, target.key
    row = TokenSource(
        profile=profile, section=credential.plugin, name=credential.name, source="none"
    )
    if key is None:
        return row.model_copy(update={"key": target.problem})
    update: dict[str, Any] = {"key": describe_key(key)}
    answer = credential.answer(key)
    if answer is not None:
        update |= {"source": answer.source, "step": answer.step}
        if answer.row is not None:
            update["id"] = answer.row[:SHORT_ID]
    if folder_chose(key):
        refused = credential.refusal(key, "a variable")
        update["refusal"] = str(refused) if refused is not None else None
    return row.model_copy(update=update)


# --------------------------------------------------------------------------- #
# The command group
# --------------------------------------------------------------------------- #


def _composition() -> CompositionResult:
    # Lazy: bootstrap is the CLI's root and imports this module.
    from untaped.runtime.bootstrap import composition  # noqa: PLC0415

    return composition()


def _key_fields(given: list[str]) -> dict[str, str]:
    """``--key FIELD=VALUE`` pairs, by field name."""
    fields: dict[str, str] = {}
    for pair in given:
        name, sep, value = pair.partition("=")
        field = name.strip().replace("-", "_")
        if not sep or not field:
            raise UsageError(f"--key takes FIELD=VALUE, not {pair!r}")
        if field in fields:
            raise UsageError(f"--key names {name.strip()} more than once")
        fields[field] = value
    return fields


_PLUGIN = "The plugin whose token it is; a menu on a terminal when left out."
_NAME = "Which token, when the plugin declares several."
_KEY = "A key field the plugin's settings don't hold, as FIELD=VALUE; repeat for several."
_STORE = "Password store to use; default: the first that works here."


class Login(Command[CoreSettings]):
    """Store a token for this run's server, in this machine's password store.

    The server is what the plugin's settings name for the profile this run
    picks (its server URL, say); it is printed before anything is asked.
    The token is read from a hidden prompt, or from stdin when stdin is not
    a terminal; --token-command stores a command that prints it instead
    (its program a bare name found on PATH or an absolute path, run from
    the config file's folder, and not at login). The password store is
    macOS security, secret-tool (Secret Service), then pass, or --store. A
    stored login wins over the plugin's variables; UNTAPED_PLUGIN__TOKEN
    still wins over it. Logging in again replaces the stored login. The
    token is not checked here: untaped doctor --online does that. A server
    a folder's settings chose is refused.

    Examples:
        $ untaped --profile prod auth login PLUGIN
        $ untaped auth login PLUGIN --token-command 'pass show work/token'
    """

    plugin: Positional[str | None] = Field(None, description=_PLUGIN)
    name: Positional[str | None] = Field(None, description=_NAME)
    token_command: str | None = Field(
        None, description="Store a command that prints the token, run each time it is needed."
    )
    store: StoreName | None = Field(None, description=_STORE)
    key: list[str] = Field(default_factory=list, description=_KEY)
    output: Output[CredentialOutcome]

    def run(self) -> CredentialOutcome:
        return _login(
            _composition(),
            self.plugin,
            self.name,
            token_command=self.token_command,
            store=self.store,
            fields=_key_fields(self.key),
        )


class List(Command[CoreSettings]):
    """Show every stored login, whichever profile it is for; never a token.

    A token command is shown by its program only. auth status shows what
    this run uses.

    Examples:
        $ untaped auth list
    """

    output: Output[StoredCredential]

    def run(self) -> Iterator[StoredCredential]:
        self.output.empty(
            f"No stored logins yet. Store one with `{command_line(Login.spelled('PLUGIN'))}`."
        )
        yield from _list()


class Forget(Command[CoreSettings]):
    """Delete the stored login for this run's server, or the one --id names.

    Takes auth login's arguments; --id reaches a stored login no profile
    names any more. With no argument on a terminal, a menu lists every
    stored login, as auth list does, and says which ones this run uses.
    Nothing is revoked on the server: revoke the token there too.

    Examples:
        $ untaped --profile prod auth forget PLUGIN --yes
        $ untaped auth forget --id 9b07e4 --dry-run
    """

    removes = INDEX

    plugin: Positional[str | None] = Field(None, description=_PLUGIN)
    name: Positional[str | None] = Field(None, description=_NAME)
    id: str | None = Field(
        None, description="The stored login's id from `auth list` (a prefix will do)."
    )
    key: list[str] = Field(default_factory=list, description=_KEY)
    confirm: Confirm
    output: Output[CredentialOutcome]

    def run(self) -> CredentialOutcome | None:
        return _forget(
            _composition(),
            self.plugin,
            self.name,
            ident=self.id,
            fields=_key_fields(self.key),
            confirm=self.confirm,
        )


class Status(Command[CoreSettings]):
    """Show where each token comes from for this run, and which password stores work here.

    Reads and runs nothing, so it cannot tell whether a stored login's
    token still exists; untaped doctor --online checks that.

    Examples:
        $ untaped auth status
        $ untaped --profile prod auth status -f json
    """

    output: Output[TokenSource]

    def run(self) -> Iterator[TokenSource]:
        yield from _status(_composition())


class Auth(Group):
    """Log in to the servers plugins talk to; keep tokens safe."""

    commands = (Login, List, Forget, Status)


def _prompt_token(ui: Ui, label: str) -> str:
    with ui.terminal(refusal="no terminal to prompt for the token; pipe it on stdin"):
        return ui.secret(label).strip()


__all__ = ["Auth"]
