"""Reading a plugin's Python files for the source rules: each parsed once.

A file that isn't UTF-8 or isn't valid Python can't be checked by the source
rules; :func:`source_files` raises for it with its path, and the caller turns
that into one finding instead of a crash.

A source rule asks the file whether a violation's line carries the
``# untaped: allow`` marker (:meth:`SourceFile.allows`), and each marker
that hid one is noted for :func:`allowed_violations`: the rule reports
nothing for it, and the run still counts what it left out.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from untaped_lint.domain.allow import allows
from untaped_lint.domain.lines import split_lines
from untaped_lint.errors import UnreadableSourceError


@dataclass(frozen=True)
class SourceFile:
    """One parsed module: its path, its lines as its syntax tree numbers them, and that tree."""

    path: Path
    lines: list[str]
    tree: ast.Module

    def allows(self, lineno: int, rule: str) -> bool:
        """Whether line ``lineno`` (from 1) carries the marker for ``rule``, a bare lint id.

        A marker that does is noted, so ask once for each violation found:
        a line that breaks nothing hides nothing.
        """
        if not allows(self.lines, lineno, rule):
            return False
        noted = _ALLOWED.get()
        if noted is not None:
            noted.append(Allowed(self.path, lineno, rule))
        return True


@dataclass(frozen=True)
class Allowed:
    """One violation a marker hid: the file and line of the marker, and the rule."""

    path: Path
    line: int
    rule: str


_ALLOWED: ContextVar[list[Allowed] | None] = ContextVar("untaped_lint_allowed", default=None)


@contextmanager
def allowed_violations() -> Iterator[list[Allowed]]:
    """Collect the violations a marker hid from the source rules run in the block."""
    noted: list[Allowed] = []
    token = _ALLOWED.set(noted)
    try:
        yield noted
    finally:
        _ALLOWED.reset(token)


def source_files(directory: Path) -> Iterator[SourceFile]:
    """Every ``*.py`` file under ``directory``, sorted, parsed once."""
    for path in sorted(directory.rglob("*.py")):
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
        except UnicodeDecodeError:
            raise UnreadableSourceError(path, "is not UTF-8") from None
        except SyntaxError as exc:
            raise UnreadableSourceError(path, f"is not valid Python (line {exc.lineno})") from None
        yield SourceFile(path, split_lines(text), tree)


def callee(node: ast.Call) -> str:
    """The called name: ``f`` for ``f(...)`` and ``obj.f(...)``, else ``""``."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def import_targets(node: ast.Import | ast.ImportFrom, package: str) -> list[str]:
    """The absolute modules ``node`` imports, resolving a relative import against ``package``.

    ``package`` is the importing module's package. ``from . import x`` binds
    the submodule ``<base>.x``; a relative import reaching above the
    top-level package resolves to nothing.
    """
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if node.level == 0:
        return [node.module] if node.module else []
    parts = package.split(".")
    if node.level > len(parts):
        return []
    base = ".".join(parts[: len(parts) - node.level + 1])
    if node.module:
        return [f"{base}.{node.module}"]
    return [base if alias.name == "*" else f"{base}.{alias.name}" for alias in node.names]
