"""Where credentials are kept: an index in core's ``state.yml`` and this machine's password store.

The index is core's state rows ``credentials`` (:data:`INDEX`, which
``Core.credentials`` holds), in ``plugins/untaped/state.yml``: one row per
stored credential, holding its plugin, name, key fields, backend, and the
entry name or argv that reads it, never the secret. The file is written
0600, as every state file is. A row's id is
:func:`untaped.sdk.network.credentials.key_id`.

Secrets go to the stores :mod:`untaped.sdk.network._token_store` drives (macOS
``security``, ``secret-tool``, ``pass``) under service ``untaped``, entry
``<plugin>/<name>/<id>``, prefixed by a short hash of the config file's path
for a config other than ``~/.untaped/config.yml`` (:func:`config_prefix`).
Two rows never share one entry. A row may instead hold a command (argv) that
prints the secret when it is needed.

Each filing gives its row a random ``stamp``. The settings digest
(:mod:`untaped.sdk.storage._digest`) names a stored login by it, so logging
in again, perhaps as another account on the same server, moves what is
cached per settings; the secret, or anything derived from it, never enters
the digest. A row without one (written before it existed) is named
``stored`` alone, and older readers ignore the key.

A moved home keeps its rows, which name entries under its earlier path, and
a new home there computes the same names. One home sees only its own rows,
so two rules keep homes apart:

- A login files under the first free name (:func:`_free_entry`): one no
  other row of this home names and the store reports missing. An entry the
  store holds that no row here names belongs to another home, or to nobody
  this home can tell, so it is left alone.
- A home deletes an entry only when it is named under the home's current
  prefix (:func:`filed_here`). One named under an earlier path may be read by
  the home now there (a copy, or a login filed before the first rule), so
  forgetting or replacing it keeps the entry and says so, with the command
  that deletes it. A copy of a home names the original's entries under the
  original's prefix: forgetting in the original deletes them.

Only this module and :mod:`untaped.sdk.network._token_store` call a store's tools.
"""

from __future__ import annotations

import hashlib
import secrets
import shlex
from collections.abc import Callable, Sequence
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from untaped.runtime.run_output import Diagnostics
from untaped.runtime.settings import resolve_config_path
from untaped.sdk._home import CONFIG_FILE, CORE, DEFAULT_HOME
from untaped.sdk.errors import ConfigError, attribution
from untaped.sdk.fields import Key
from untaped.sdk.network._token_store import StoreName, TokenStore, no_store, pick_store
from untaped.sdk.network.auth import (
    check_found,
    check_program,
    forget_token_command,
    read_command,
)
from untaped.sdk.network.credentials import (
    SHORT_ID,
    BoundSecret,
    UnreadableCredential,
    describe_key,
    key_data,
)
from untaped.sdk.storage.state import StateRows
from untaped.sdk.words import run_hint

if TYPE_CHECKING:
    from untaped.sdk.network.credentials import Credential, CredentialKey

Backend = Literal["security", "secret-tool", "pass", "command", "memory"]
"""How a row's secret is read: a store's tool, the row's own command, or
``untaped.sdk.testing``'s in-memory store (tests only)."""


class SecretStore(Protocol):
    """A store secrets are written to and read from: a :class:`TokenStore`, or a test's own."""

    @property
    def name(self) -> str: ...

    def preflight(self) -> None: ...

    def save(self, entry: str, token: str, *, label: str | None = None) -> None: ...

    def delete(self, entry: str) -> None: ...

    def gone(self, entry: str) -> bool: ...

    def describe(self, entry: str) -> str: ...


class ReadableStore(SecretStore, Protocol):
    """A store that reads an entry itself, rather than through a command (a test's)."""

    def read(self, entry: str) -> str: ...


_diag = Diagnostics()

_TEST_STORE: ContextVar[ReadableStore | None] = ContextVar("untaped_test_store", default=None)


def set_test_store(store: ReadableStore | None) -> Token[ReadableStore | None]:
    """Use ``store`` instead of this machine's (``untaped.sdk.testing``'s in-memory store)."""
    return _TEST_STORE.set(store)


def reset_test_store(token: Token[ReadableStore | None]) -> None:
    """Undo :func:`set_test_store`."""
    _TEST_STORE.reset(token)


class CredentialRow(BaseModel):
    """One stored credential in the index: what it is for and how to read it, never the secret."""

    model_config = ConfigDict(frozen=True)

    id: Annotated[str, Key] = Field(
        description="sha256 of the plugin, name and key: what the row answers."
    )
    plugin: str
    name: str
    key: dict[str, JsonValue] = Field(
        default_factory=dict, description="The key's fields that differ from their default."
    )
    backend: Backend
    entry: str | None = Field(default=None, description="The store entry, for a store backend.")
    argv: list[str] | None = Field(default=None, description="The command, for `command`.")
    label: str = Field(default="", description="How the store shows it: `github token url=…`.")
    stamp: str | None = Field(
        default=None,
        description=(
            "Random, new at each login filed: the settings digest names the login by it, never "
            "by its secret. A row from before 12.1 has none."
        ),
    )

    @property
    def short(self) -> str:
        """The id as ``auth list`` shows it."""
        return self.id[:SHORT_ID]

    @property
    def store(self) -> SecretStore | None:
        """The store a store-backed row reads from."""
        if self.backend == "command":
            return None
        if self.backend == "memory":
            return _memory_store()
        return TokenStore(self.backend)

    def where(self) -> str:
        """Where the secret lives, for messages: the store's entry, or ``command: <program> …``."""
        store = self.store
        if store is not None and self.entry is not None:
            return store.describe(self.entry)
        program = (self.argv or ["?"])[0]
        return f"command: {program}{' …' if len(self.argv or []) > 1 else ''}"


#: Core's ``credentials``: the index's rows, read with no plugin class imported.
#: ``Core.credentials`` holds it, and ``auth forget`` removes its rows.
INDEX = StateRows[CredentialRow]()._bound_to(CORE, "credentials")


def rows() -> list[CredentialRow]:
    """Every stored row, in file order."""
    return INDEX.all()


def find_row(ident: str) -> CredentialRow | None:
    """The row filed under the full id ``ident``, or ``None``."""
    return INDEX.get(ident)


def ids_by_prefix(prefix: str) -> list[str]:
    """The ids starting with ``prefix`` (``auth forget --id``), a damaged row's too."""
    wanted = prefix.strip().lower()
    known = INDEX.keys()  # not the rows: a damaged one is found too
    return [ident for ident in known if ident.startswith(wanted)] if wanted else []


def read_row(
    row: CredentialRow, *, origin: str | None, login: Callable[[], list[str]]
) -> BoundSecret:
    """The secret ``row`` points at, read on first use, bound to ``origin``.

    A read that fails raises :class:`UnreadableCredential`; ``login`` gives
    the argv filing the credential again, asked only then.
    """
    try:
        read = _reader(row)
    except ConfigError as exc:
        raise _unreadable(exc, login()) from exc

    def guarded() -> str:
        try:
            return read()
        except ConfigError as exc:
            raise _unreadable(exc, login()) from exc

    return BoundSecret(guarded, origin=origin, source=f"stored {row.short}")


def _reader(row: CredentialRow) -> Callable[[], str]:
    """What reads ``row``'s secret: its command, or its store entry."""
    store, entry = row.store, row.entry
    if isinstance(store, TokenStore) or store is None or entry is None:
        argv = _read_argv(row)
        setting = f"the stored {row.plugin} {row.name} ({row.short})"
        return lambda: read_command(argv, setting=setting)
    readable = cast("ReadableStore", store)
    return lambda: readable.read(entry)


def _unreadable(error: ConfigError, login: list[str]) -> UnreadableCredential:
    """``error`` as the stored credential's read failure, naming ``login`` unless it has a fix.

    A failure with its own hint, or one a retry can clear (a locked store,
    a prompt nobody saw), is not fixed by storing the credential again.
    """
    fields = attribution(error)
    own = bool(error.hint) or error.retryable
    if not own:
        fields["hint"] = f"{run_hint(shlex.join(login))} to store it again"
    unreadable = UnreadableCredential(str(error), **fields)
    unreadable.login = None if own else login
    return unreadable


def store_available() -> bool:
    """Whether a token has a store to go to: this machine's, or a test's."""
    return _TEST_STORE.get() is not None or pick_store() is not None


def _memory_store() -> ReadableStore:
    store = _TEST_STORE.get()
    if store is None:
        raise ConfigError(
            "a stored credential names untaped.sdk.testing's in-memory store, which only tests use",
            hint=f"{run_hint('auth forget --id ID')}, then log in again",
        )
    return store


def _read_argv(row: CredentialRow) -> list[str]:
    store = row.store
    if isinstance(store, TokenStore) and row.entry is not None:
        return store.read_argv(row.entry)
    if not row.argv:
        raise ConfigError(
            f"the stored {row.plugin} {row.name} ({row.short}) names no command",
            hint=f"{run_hint(f'auth forget --id {row.short}')}, then log in again",
        )
    return list(row.argv)


def config_prefix() -> str:
    """The entry prefix for this home's config file: ``""`` for the default home's, else a hash.

    So two homes on one machine never read each other's entries.
    """
    path = resolve_config_path().expanduser().absolute()
    if path == (DEFAULT_HOME / CONFIG_FILE).expanduser().absolute():
        return ""
    return hashlib.sha256(str(path).encode()).hexdigest()[:8] + "/"


def entry_for(credential: Credential[Any], ident: str) -> str:
    """The store entry for key id ``ident``: ``[<cfg>/]<plugin>/<name>/<id>``."""
    return f"{config_prefix()}{credential.plugin}/{credential.name}/{ident[:16]}"


def filed_here(row: CredentialRow) -> bool:
    """Whether ``row``'s entry is named under this home's current prefix, so it may be deleted.

    An entry named under an earlier path of a moved home may be read by
    whichever home now lives there; only that home could tell.
    """
    if row.entry is None:
        return False
    return row.entry.startswith(f"{config_prefix()}{row.plugin}/{row.name}/")


#: How many names a login tries before giving up (see :func:`_free_entry`).
_NAMES_TRIED = 10


def _free_entry(
    store: SecretStore, credential: Credential[Any], ident: str, old: CredentialRow | None
) -> str:
    """The entry a login for key id ``ident`` files under in ``store``.

    The first of ``<entry>``, ``<entry>-<more of the id>``, then that
    followed by ``-2``, ``-3``… that is ``old``'s own entry (a rotation
    replaces it in place), or that no other row here names and ``store``
    reports missing: an entry it holds may be another home's.
    """
    base = entry_for(credential, ident)
    longer = f"{base}-{ident[16:24]}"
    names = [base, longer, *(f"{longer}-{n}" for n in range(2, _NAMES_TRIED))]
    named = {row.entry for row in rows() if row.id != ident}
    for name in names:
        if old is not None and (old.backend, old.entry) == (store.name, name):
            return name
        if name not in named and store.gone(name):
            return name
    raise ConfigError(
        f"{store.name} holds an entry under every name tried for this login "
        f"({store.describe(names[0])} and {len(names) - 1} more), or did not say it does not; "
        "nothing was stored",
        hint=f"{run_hint('auth list')} to see this home's logins",
    )


def label_for(credential: Credential[Any], key: CredentialKey) -> str:
    """``github token url=https://…``: how a store lists the entry."""
    return f"{credential.label} {describe_key(key)}"


def _row(
    credential: Credential[Any], key: CredentialKey, ident: str, **values: Any
) -> CredentialRow:
    """A new row for a login being filed, with a fresh :attr:`CredentialRow.stamp`."""
    return CredentialRow(
        id=ident,
        plugin=credential.plugin,
        name=credential.name,
        key=key_data(key),
        label=label_for(credential, key),
        stamp=secrets.token_hex(8),
        **values,
    )


def store_token(
    credential: Credential[Any],
    key: CredentialKey,
    token: str,
    *,
    backend: str | None = None,
    store: SecretStore | None = None,
) -> str:
    """Save ``token`` to a password store for ``key`` and file its row; where it went.

    The store is ``store`` (from :func:`ready_store`), else the named one,
    else the first usable one. The secret is written and read back before
    the row is filed, so a failure files nothing. An entry another row
    names, or that the store holds for no row here, is never reused
    (:func:`_free_entry`).
    """
    if store is None:
        store = ready_store(credential, backend)
    ident = credential.id(key)
    old = find_row(ident)
    entry = _free_entry(store, credential, ident, old)
    store.save(entry, token, label=label_for(credential, key))
    _forget_read(store, entry)
    INDEX.put(_row(credential, key, ident, backend=cast("Backend", store.name), entry=entry))
    if old is not None and (old.backend, old.entry) != (store.name, entry):
        try:
            _delete_entry(old)
        except ConfigError as exc:
            _diag.warning(f"stored, but the replaced entry {old.where()} stays: {exc}")
    return store.describe(entry)


def ready_store(credential: Credential[Any], backend: str | None = None) -> SecretStore:
    """The store a token for ``credential`` goes to, tested with a throwaway value.

    ``auth login`` calls it before asking for the token, so nobody pastes
    one only to learn it has nowhere to go.
    """
    store: SecretStore | None = _TEST_STORE.get() or pick_store(_store_name(backend))
    if store is None:
        message, fix = no_store()
        ways = [f"{fix}, then this command again"] if fix else []
        ways += ways_without_store(credential)
        raise ConfigError(message, hint="\n".join(["do one of:", *(f"  {way}" for way in ways)]))
    store.preflight()
    return store


def ways_without_store(credential: Credential[Any]) -> list[str]:
    """How ``credential``'s secret is given with no password store: a command, a variable.

    The command line is the login for the key this run reads.
    """
    noun = credential.name.replace("_", " ")
    login = f"{credential.login_line()} --token-command 'CMD'"
    return [
        f"{run_hint(login)}, where CMD prints the {noun}",
        f"set {secret_variable(credential)}",
    ]


def secret_variable(credential: Credential[Any]) -> str:
    """The variable to set ``credential``'s secret in: the first it declares, else its
    ``UNTAPED_<PLUGIN>__<NAME>``."""
    from untaped.runtime.settings_env import env_var_name  # noqa: PLC0415

    if credential.env:
        return credential.env[0]
    return env_var_name([credential.plugin, credential.name])


def store_command(credential: Credential[Any], key: CredentialKey, argv: Sequence[str]) -> str:
    """File a row reading the secret from ``argv`` when it is needed; how it reads.

    The command is not run here, but its program is looked up: a bare name
    nothing on ``PATH`` answers is refused before the row it would replace,
    and that row's store entry, are touched.
    """
    command = [str(part) for part in argv]
    if not command or not command[0].strip():
        raise ConfigError("the token command is empty", category="usage")
    check_program(command, setting="--token-command", category="usage")
    check_found(command, setting="--token-command", category="usage")
    ident = credential.id(key)
    old = find_row(ident)
    INDEX.put(_row(credential, key, ident, backend="command", argv=command))
    if old is not None:
        _delete_entry(old)
    return f"will run `{shlex.join(command)}` from the config folder when this token is needed"


def forget_row(ident: str) -> CredentialRow | None:
    """Delete the row ``ident`` and its store entry; the row, or ``None`` when absent."""
    row = find_row(ident)
    if row is None:
        return None
    _delete_entry(row)
    INDEX.delete(ident)
    return row


def _delete_entry(row: CredentialRow) -> None:
    """Delete ``row``'s store entry unless another row still names it or it is not
    :func:`filed_here`, which a warning says, with the command that deletes it."""
    store = row.store
    if store is None or row.entry is None:
        return
    if any(other.entry == row.entry and other.id != row.id for other in rows()):
        return
    if not filed_here(row):
        remove = (
            f"run `{shlex.join(store.delete_argv(row.entry))}` to delete it"
            if isinstance(store, TokenStore)
            else None
        )
        _diag.warning(
            f"kept {store.describe(row.entry)}: it was filed when this home was at another "
            "path, and a home there may read it",
            hint=None if remove is None else f"if none does, {remove}",
        )
        return
    try:
        store.delete(row.entry)
    except ConfigError:
        if not store.gone(row.entry):
            raise
    _forget_read(store, row.entry)


def read_again(ident: str) -> None:
    """Drop what this process read for the row ``ident``: its next read asks the store again.

    For a caller that checks a stored credential more than once in a run
    (``setup``): what its command answers may have changed in between.
    """
    row = find_row(ident)
    if row is None:
        return
    try:
        argv = _read_argv(row)
    except ConfigError:  # no command reads it (a damaged row, a test's memory store)
        return
    forget_token_command(argv)


def _forget_read(store: SecretStore, entry: str) -> None:
    """Drop what this process read from ``entry``: the entry now holds something else.

    An entry is read by a command, once per process; a run that reads a
    credential, replaces it and reads again (``setup``) must get the new one.
    """
    if isinstance(store, TokenStore):
        forget_token_command(store.read_argv(entry))


def _store_name(backend: str | None) -> StoreName | None:
    if backend is None:
        return None
    if backend not in ("security", "secret-tool", "pass"):
        raise ConfigError(
            f"unknown store {backend!r}; known: security, secret-tool, pass", category="usage"
        )
    return backend  # type: ignore[return-value]


__all__ = [
    "INDEX",
    "Backend",
    "CredentialRow",
    "ReadableStore",
    "SecretStore",
    "config_prefix",
    "entry_for",
    "filed_here",
    "find_row",
    "forget_row",
    "ids_by_prefix",
    "label_for",
    "read_again",
    "read_row",
    "reset_test_store",
    "rows",
    "set_test_store",
    "store_available",
    "store_command",
    "store_token",
]
