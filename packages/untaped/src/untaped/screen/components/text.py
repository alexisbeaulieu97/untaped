"""Single-line editing shared by the text components: a buffer and the keys that edit it.

:class:`EditBuffer` is plain data (text and caret position) with the editing
keys as methods that return the next buffer, so ``TextInput``, ``SecretInput``
and ``NumberInput`` edit the same way and nothing about editing lives in their
views. A key that is not an editing key gives ``None`` (the component does not
consume it); an editing key that changes nothing gives an equal buffer.

The keys are the arrows, ``home`` and ``end`` (``ctrl-a`` and ``ctrl-e`` too),
``ctrl-left`` and ``ctrl-right`` (a word at a time), ``backspace`` and
``delete``, ``ctrl-w`` and ``ctrl-delete`` (delete the word before or after the
caret), ``ctrl-k`` (delete to the end of the line) and ``ctrl-u`` (clear the
line).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from untaped.screen.core import is_text

__all__ = ["EditBuffer"]

#: A word is what blanks separate: the one that ends at the caret (with the blanks after
#: it), and the one that starts at it (with the blanks before it).
_WORD_BEFORE = re.compile(r"\S+\s*$")
_WORD_AFTER = re.compile(r"^\s*\S+")
#: What separates the lines and columns of pasted text, with the blanks around it.
_BREAK = re.compile(r"\s*[\t\n\r\v\f\x1c-\x1e\x85\u2028\u2029]\s*")


def _word_left(before: str, after: str) -> tuple[str, str]:
    kept = _WORD_BEFORE.sub("", before)
    return kept, before[len(kept) :] + after


def _word_right(before: str, after: str) -> tuple[str, str]:
    rest = _WORD_AFTER.sub("", after)
    return before + after[: len(after) - len(rest)], rest


#: Each editing key as a function of the text before and after the caret, returning both.
_EDITS: Mapping[str, Callable[[str, str], tuple[str, str]]] = {
    "left": lambda before, after: (before[:-1], before[-1:] + after),
    "right": lambda before, after: (before + after[:1], after[1:]),
    "home": lambda before, after: ("", before + after),
    "end": lambda before, after: (before + after, ""),
    "ctrl-a": lambda before, after: ("", before + after),
    "ctrl-e": lambda before, after: (before + after, ""),
    "ctrl-left": _word_left,
    "ctrl-right": _word_right,
    "backspace": lambda before, after: (before[:-1], after),
    "delete": lambda before, after: (before, after[1:]),
    "ctrl-w": lambda before, after: (_WORD_BEFORE.sub("", before), after),
    "ctrl-delete": lambda before, after: (before, _WORD_AFTER.sub("", after)),
    "ctrl-k": lambda before, after: (before, ""),
    "ctrl-u": lambda before, after: ("", ""),
}


@dataclass(frozen=True)
class EditBuffer:
    """Text and the caret's position in it (``0`` to ``len(text)``)."""

    text: str = ""
    cursor: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "cursor", max(0, min(self.cursor, len(self.text))))

    def key(self, name: str, *, allowed: str | None = None) -> EditBuffer | None:
        """The buffer after key ``name``, or ``None`` when ``name`` does not edit.

        A character of text (:func:`~untaped.screen.core.is_text`) is inserted
        unless ``allowed`` is given and does not contain it.
        """
        edit = _EDITS.get(name)
        if edit is not None:
            before, after = edit(self.text[: self.cursor], self.text[self.cursor :])
            return EditBuffer(before + after, len(before))
        if is_text(name):
            return self.paste(name, allowed=allowed)
        return None

    def paste(self, text: str, *, allowed: str | None = None) -> EditBuffer:
        """The buffer with ``text`` inserted at the caret, as one line.

        Each run of line breaks and tabs, with the blanks around it, becomes one
        space, so the words of pasted lines stay apart; a run at either end of
        the paste (the line break that ends a copied line) adds nothing. Other
        control characters are dropped.

        With ``allowed`` the paste is all or nothing: surrounding whitespace
        (a trailing line break) is trimmed, and when any other character is not
        in ``allowed`` the buffer is returned unchanged rather than keeping
        the characters that were.
        """
        if allowed is None:
            joined = " ".join(part for part in _BREAK.split(text) if part)
            clean = "".join(char for char in joined if is_text(char))
        else:
            clean = text.strip()
            if any(char not in allowed for char in clean):
                return self
        before, after = self.text[: self.cursor], self.text[self.cursor :]
        return EditBuffer(before + clean + after, self.cursor + len(clean))
