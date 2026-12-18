"""Words typed for something core spells another way, and the hint each one gets.

``untaped login`` and ``untaped profile use prod`` are first guesses, not
slips of the hand: no near spelling answers them, so the "command not
found" error (:mod:`untaped.runtime.wrong_guess`) ends with where the thing
lives. The table is core's own; a plugin declares none.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from untaped.core.profile.picking import ways
from untaped.sdk.words import run_hint

#: Under ``untaped``: the word typed, and the command that does it.
MOVED: dict[str, str] = {"login": "auth login", "logout": "auth forget"}
#: Under ``untaped profile``: the words typed to pick one, which no command does.
PICKS = frozenset({"use", "switch", "select"})


def hint(path: tuple[str, ...], word: str, rest: Sequence[str]) -> str | None:
    """The hint for ``word`` typed under ``path``, ``rest`` after it; ``None`` for most words."""
    if not path and word in MOVED:
        return run_hint(shlex.join([*MOVED[word].split(), *_leading_words(rest)]))
    if path == ("profile",) and word in PICKS:
        name = next(iter(_leading_words(rest)), "NAME")
        return f"a profile is picked where a command runs: {ways(name)}"
    return None


def _leading_words(tokens: Sequence[str]) -> list[str]:
    """The tokens before the first option: the arguments the hint carries over."""
    words: list[str] = []
    for token in tokens:
        if token.startswith("-"):
            break
        words.append(token)
    return words
