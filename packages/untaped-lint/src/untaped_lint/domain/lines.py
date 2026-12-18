"""A text's lines, numbered as an editor numbers them.

A line ends at ``\\n``, ``\\r\\n`` or ``\\r`` and nowhere else: what a file
opened with universal newlines gives, and how Python's parser counts a
node's ``lineno``. ``str.splitlines()`` also breaks at a form feed, a
vertical tab and the Unicode separators, so a number taken from it names
another line than the one the editor shows. Every line number lint reads or
reports (a rule's ``file.lines``, a YAML key's line, the line an
``# untaped: allow`` marker is looked for on) is counted here.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Sequence

_BREAK = re.compile(r"\r\n|\r|\n")


def split_lines(text: str) -> list[str]:
    """The lines of ``text`` without their newlines; a final newline starts no line."""
    lines = _BREAK.split(text)
    if not lines[-1]:
        lines.pop()
    return lines


def line_starts(text: str) -> list[int]:
    """The offset in ``text`` of each line's first character, the first line's ``0``."""
    return [0, *(found.end() for found in _BREAK.finditer(text))]


def line_at(starts: Sequence[int], offset: int) -> int:
    """The line, from 1, holding the character at ``offset``, given its text's ``starts``."""
    return bisect_right(starts, offset)
