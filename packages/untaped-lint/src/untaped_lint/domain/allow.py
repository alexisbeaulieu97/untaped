"""The inline ``# untaped: allow <rule>[, <rule>...]`` marker.

The engine drops a finding whose line carries this marker for its rule,
whichever rule made it; lint's own source rules skip the violation as they
read the file, which covers a finding that names its file and no line, and
note it so the run counts both alike. Use it only where the code must do
the flagged thing. A rule is named bare
(``error-case``) or with the key of whoever reports it (``lint.error-case``),
as ``untaped lint`` prints it.
"""

from __future__ import annotations

import re

_NAME = r"[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)?"
_MARKER = re.compile(rf"#\s*untaped:\s*allow\s+({_NAME}(?:\s*,\s*{_NAME})*)")


def allowed_names(line: str) -> frozenset[str]:
    """The rule names ``line``'s marker allows, as written (bare or ``<key>.<id>``)."""
    match = _MARKER.search(line)
    if match is None:
        return frozenset()
    return frozenset(name.strip() for name in match.group(1).split(","))


def allows(source_lines: list[str], lineno: int, rule: str) -> bool:
    """Whether line ``lineno`` (1-based) of ``source_lines`` allows ``rule``.

    ``rule`` is the bare id of one of lint's conventions; the marker may name
    it bare or as ``lint.<rule>``.
    """
    if not 1 <= lineno <= len(source_lines):
        return False
    names = allowed_names(source_lines[lineno - 1])
    return rule in names or f"lint.{rule}" in names
