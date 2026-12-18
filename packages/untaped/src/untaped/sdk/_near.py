"""A near spelling of a name nothing answers to, and the sentence that offers it.

``not_found`` (:mod:`untaped.sdk.words`) and core's command-line errors
guess here, so one bar decides what counts as a slip of the hand. The bar
is high on purpose: an unrelated word gets no guess, and the list of what
exists, which follows a guess, answers it instead.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from untaped.sdk.words import q

#: How alike two spellings must be (difflib's ratio) before one is offered
#: for the other: ``conifg`` for ``config`` (0.83) and ``prd`` for ``prod``
#: (0.86) pass; ``login`` for ``plugin`` (0.73) and ``resume`` for ``remove``
#: (0.67) do not. Two neighbouring letters typed the wrong way round always
#: pass (``lsit`` for ``list``), which the ratio alone refuses in a short word.
_BAR = 0.8


def near(word: str, names: Iterable[object], *, limit: int = 2) -> list[str]:
    """The ``names`` that ``word`` is most likely a slip of, closest first; none when none is close.

    Letter case never counts, and ``word`` itself is never its own guess.
    """
    import difflib  # noqa: PLC0415 - only a name that was not found pays

    wanted = word.casefold()
    scored: list[tuple[float, str]] = []
    for name in dict.fromkeys(str(each) for each in names):
        if name == word:
            continue
        folded = name.casefold()
        ratio = difflib.SequenceMatcher(None, wanted, folded, autojunk=False).ratio()
        if ratio >= _BAR or _swapped(wanted, folded):
            scored.append((ratio, name))
    scored.sort(key=lambda each: -each[0])
    return [name for _, name in scored[:limit]]


def _swapped(one: str, other: str) -> bool:
    """Whether ``one`` is ``other`` with two neighbouring letters the wrong way round."""
    if len(one) != len(other):
        return False
    differ = [at for at, (a, b) in enumerate(zip(one, other, strict=True)) if a != b]
    return (
        len(differ) == 2
        and differ[1] == differ[0] + 1
        and one[differ[0]] == other[differ[1]]
        and one[differ[1]] == other[differ[0]]
    )


def did_you_mean(like: Sequence[str], *, quoted: bool = True) -> str:
    """The question offering ``like``: ``did you mean 'a'?``, ``did you mean 'a' or 'b'?``.

    An option is offered bare (``quoted=False``): ``did you mean --online?``.
    """
    names = [q(name) if quoted else name for name in like]
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"
    return f"did you mean {listed}?"


def with_guess(
    message: str,
    like: Sequence[str],
    known: Sequence[str] | None = None,
    *,
    quoted: bool = True,
) -> str:
    """``message``, then the guess if there is one, then what exists if it is listed.

    ``setting not found: 'x'; did you mean 'y'? known: y, z``: the guess
    never replaces the list, since a wrong guess alone answers nothing. An
    empty ``known`` reads ``known: none``; ``None`` lists nothing.
    """
    if like:
        message = f"{message}; {did_you_mean(like, quoted=quoted)}"
    if known is None:
        return message
    return f"{message}{' ' if like else '; '}known: {', '.join(known) if known else 'none'}"
