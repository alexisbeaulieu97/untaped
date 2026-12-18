"""What a command word or an option nothing answers to is answered with.

A first guess is often a real verb of another group (``remove`` where this
group says ``delete``), so the sibling that means the same is offered before
any near spelling (:data:`_SYNONYMS`). A near spelling passes the SDK's bar
(:func:`untaped.sdk._near.near`), is never a word's opposite, and is never a
command that takes something away unless the word typed means that too: a
wrong guess there costs more than no guess. An option is completed from its
first letters (``--org`` for ``--organization``) before it is respelled.
A word that is spelled another way altogether (``help``, ``login``) gets a
hint naming the command (:func:`elsewhere`), and a list of commands too long
to print whole ends with the help page that holds it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from itertools import chain as _chain
from typing import TYPE_CHECKING

from untaped.sdk._near import near
from untaped.sdk.words import run_hint

if TYPE_CHECKING:
    from cyclopts import App
    from cyclopts.argument import ArgumentCollection

#: The words for taking something away, the usual spelling first.
_TAKES_AWAY = ("remove", "delete", "rm", "uninstall", "forget", "unset", "logout")
#: Words that mean the same from one group to the next; in each, the one a
#: group has is offered for the one it lacks, earlier spellings first.
_SYNONYMS: tuple[tuple[str, ...], ...] = (
    _TAKES_AWAY,
    ("list", "ls"),
    ("get", "show"),
    ("create", "add", "new", "init", "install"),
    ("update", "sync", "refresh"),
    ("run", "launch"),
    ("ping", "whoami"),
)
#: Commands that take something away: none is the spelling fix of a word
#: that does not mean it (``resume`` is never answered with ``remove``).
_DESTRUCTIVE = frozenset({*_TAKES_AWAY, "prune", "purge", "clear", "reset", "drop", "destroy"})
#: How many siblings an unknown command's error lists before it cuts the list.
_LISTED = 8
#: The fewest characters of an option (its dashes included) a guess goes by.
_OPTION_STEM = 4


def command_guess(word: str, siblings: Sequence[str]) -> list[str]:
    """The ``siblings`` to offer for the unknown command ``word``: by meaning, then by spelling."""
    wanted = word.casefold()
    group = next((each for each in _SYNONYMS if wanted in each), ())
    same = sorted((name for name in siblings if name in group), key=group.index)
    if same:
        return same[:2]
    return [
        name
        for name in near(word, siblings)
        if (name not in _DESTRUCTIVE or group is _TAKES_AWAY) and not _opposites(wanted, name)
    ]


def _opposites(one: str, other: str) -> bool:
    """Whether one word undoes the other (``unarchive``, ``archive``), however alike they read."""
    return one == f"un{other}" or other == f"un{one}"


def option_guess(option: str, names: Iterable[str]) -> list[str]:
    """The options among ``names`` to offer for the unknown ``option``.

    The one or two it begins (``--org`` for ``--organization``), else a near
    spelling; a short option, or a stem too short to go by, gets none.
    """
    typed = option.partition("=")[0]
    if not typed.startswith("--") or len(typed) < _OPTION_STEM:
        return []
    long = sorted({name for name in names if name.startswith("--") and name != typed})
    begun = [name for name in long if name.startswith(typed)]
    if begun:
        return begun if len(begun) <= 2 else []
    stems = {name[2:]: name for name in long}
    return [stems[stem] for stem in near(typed[2:], stems)]


def option_names(arguments: ArgumentCollection | None, *, hidden: bool = False) -> list[str]:
    """Every option a line may spell at a command: the command's own, the root's and help.

    The ones ``--help`` hides (a deprecated spelling) count only with ``hidden``.
    """
    from untaped.runtime.root_options import ROOT_FLAGS  # noqa: PLC0415 - it imports cli_run

    own = () if arguments is None else (each.names for each in arguments if hidden or each.show)
    return [*_chain.from_iterable(own), *sorted(ROOT_FLAGS), "--help"]


def siblings(app: App) -> list[str]:
    """The commands ``app`` shows in its help, in its order."""
    return [
        name
        for name in app
        if not name.startswith("-") and name not in app.help_flags and app[name].show
    ]


def listed(names: Sequence[str]) -> tuple[list[str], bool]:
    """``names`` as an error lists them, and whether the list was cut (it then ends in ``…``)."""
    if len(names) <= _LISTED:
        return list(names), False
    return [*names[:_LISTED], "…"], True


def elsewhere(app: App, path: Sequence[str], word: str, rest: Sequence[str]) -> str | None:
    """The hint for a ``word`` that is spelled another way, typed under ``path``; ``None`` for most.

    ``app`` is the group ``word`` was looked up in and ``rest`` the tokens
    after it. ``help`` is the ``--help`` of whatever ``rest`` names; core's
    own words come from its table (:mod:`untaped.core.elsewhere`).
    """
    if word == "help":
        return run_hint(" ".join([*path, *_command_words(app, rest), "--help"]))
    if word == "version" and not path:
        return run_hint("--version")
    from untaped.core.elsewhere import hint  # noqa: PLC0415 - only an unknown command pays

    return hint(tuple(path), word, rest)


def help_hint(path: Sequence[str]) -> str:
    """The hint naming the help page that lists every command under ``path``."""
    return run_hint(" ".join([*path, "--help"]))


def _command_words(app: App, tokens: Sequence[str]) -> list[str]:
    """The leading ``tokens`` that name a command under ``app``, as registered."""
    from untaped.runtime.root_options import resolve_command  # noqa: PLC0415 - it imports cli_run

    words: list[str] = []
    for token in tokens:
        name = None if token.startswith("-") else resolve_command(app, token)
        if name is None:
            break
        words.append(name)
        app = app[name]
    return words
