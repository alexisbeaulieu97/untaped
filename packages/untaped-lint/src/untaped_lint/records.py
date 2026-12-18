"""The lint records: a rule, a finding, the tree lint reads, and where a finding is.

Composition names each kind after its model. A rule's id is bare
(``default-branch``); the engine prefixes it with the provider's plugin
(``acme.default-branch``), so nobody types a public id in source. A rule
reads one record model, its subject; a ``Tree`` is the subject lint builds
itself: the files of a repository, read through ``tree.files(*globs)``.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from untaped.sdk import (
    AbsolutePath,
    Column,
    Failure,
    InstalledPlugin,
    Issued,
    OutcomeRecord,
    Record,
    Source,
    TargetRecord,
    Whole,
    kind_of,
)
from untaped_lint.domain.glob import matches
from untaped_lint.domain.lines import line_at, line_starts, split_lines

type Severity = Literal["error", "warning"]
"""The diagnostic level words: an error fails the run (exit 3), a warning doesn't."""

RULE_ID = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"
"""What a provider declares: a bare kebab-case id; the owner prefixes it."""

_ANY_ID = r"^([a-z][a-z0-9]*(-[a-z0-9]+)*\.)?[a-z][a-z0-9]*(-[a-z0-9]+)*$"
"""A rule row's id: bare as a provider declares it, or public as ``lint rules`` lists it."""


class Rule(Issued):
    """One convention a provider enforces, as ``untaped lint rules`` lists it."""

    id: Annotated[
        str,
        Column,
        Field(
            pattern=_ANY_ID,
            description="Bare as its provider declares it (`no-print`); `lint rules` lists "
            "it public (`house.no-print`).",
        ),
    ]
    reads: Annotated[str, Column] = Field(
        description="The kind of record the rule reads, written by `rule()` from its parameter."
    )
    severity: Annotated[Severity, Column]
    applies: Annotated[bool | None, Column] = Field(
        None,
        description="Whether a run in this directory applies it, as `lint rules` works it out; "
        "empty for a rule over records, which runs on the records it is given.",
    )
    summary: Annotated[str, Column, Whole] = Field(
        description="The convention in one sentence, as an agent reads it."
    )


class _Location(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FileLocation(_Location):
    """A place in a file: ``src/a.py:12:3``.

    The engine reads ``line`` of ``path`` for ``# untaped: allow``, so the
    path says where the file is: from the run's tree root, or absolute.
    """

    path: str = Field(
        description="From the run's tree root, `/`-separated, or absolute; never from the cwd."
    )
    line: int | None = None
    column: int | None = None

    def table_text(self) -> str:
        """``path:line:column``, as far as it is known."""
        if self.line is None:
            return self.path
        return ":".join([self.path, *(str(n) for n in (self.line, self.column) if n is not None)])


class DocumentLocation(_Location):
    """One document of a multi-document file, from 1: ``templates.yml#2``."""

    path: str
    index: int

    def table_text(self) -> str:
        """``path#index``."""
        return f"{self.path}#{self.index}"


class ResourceLocation(_Location):
    """A resource with no file: ``deployments/14``, maybe with its URL."""

    id: str
    url: str | None = None

    def table_text(self) -> str:
        """The resource's id."""
        return self.id


type Location = FileLocation | DocumentLocation | ResourceLocation


class Finding(Issued):
    """One place where a subject breaks a rule."""

    rule: Annotated[str, Column, Whole] = Field(
        description="The public id once the engine prefixed it: `lint.error-case`, `acme.no-print`."
    )
    severity: Annotated[Severity, Column]
    target: Annotated[str, Column] = Field(
        description=(
            "What the finding is about, spelled by the subject's owner (an ignore glob matches it)."
        )
    )
    message: Annotated[str, Column]
    location: Annotated[Location | None, Column, Whole] = None
    hint: str | None = None
    fix: list[str] | None = Field(
        default=None,
        description="Arguments after `untaped` that fix it, as a doctor check's `fix`.",
    )
    error: Failure | None = Field(
        default=None,
        description=(
            "The error a rule raised, set only on the row that carries it: the engine counts it "
            "as a failure."
        ),
    )


class Tree(Record):
    """The files of a repository: tracked plus untracked-not-ignored, minus ``exclude:``.

    A rule reading ``Tree`` asks for files by glob (``*`` stops at ``/``,
    ``**`` crosses it). A file that isn't UTF-8 is never handed to a rule:
    lint reports it once as ``lint.unreadable-file``.
    """

    root: AbsolutePath
    paths: tuple[str, ...] = Field(description="Relative to `root`, `/`-separated, sorted.")

    def files(self, *globs: str) -> Iterator[File]:
        """Each file whose path matches one of ``globs`` (every file with none), in order."""
        for path in self.paths:
            if globs and not any(matches(pattern, path) for pattern in globs):
                continue
            try:
                text = (Path(self.root) / path).read_text(encoding="utf-8")
            except UnicodeDecodeError:
                _skipped(path)
                continue
            except FileNotFoundError:  # removed since the tree was listed
                continue
            yield File(path=path, text=text)


@dataclass(frozen=True)
class File:
    """One file of a :class:`Tree`: its path from the root and its text."""

    path: str
    text: str

    @cached_property
    def lines(self) -> list[str]:
        """The file's lines as an editor numbers them: a line ends at a newline, nowhere else."""
        return split_lines(self.text)

    def json(self) -> Any:
        """The file parsed as JSON; a parse error is the rule's raise."""
        return json.loads(self.text)

    def yaml(self) -> Any:
        """The file's one YAML document (``yaml.safe_load``); a parse error is the rule's raise.

        A file of several documents is one too: :meth:`yaml_documents` reads each.
        """
        try:
            return yaml.safe_load(self.text)
        except yaml.composer.ComposerError as exc:
            if exc.problem != "but found another document":
                raise
            problem = f"{exc.problem}; yaml_documents() reads each one"
            raise type(exc)(exc.context, exc.context_mark, problem, exc.problem_mark) from None

    def yaml_documents(self) -> list[YamlDocument]:
        """Every YAML document of the file, in order; a parse error is the rule's raise.

        An empty document between two ``---`` is counted, its value
        ``None`` and its line its ``---``, so an ``index`` is the document's
        place in the file. A file with no document (empty, or comments
        only) has none.
        """
        loader = _Loader(self.text)
        starts = line_starts(self.text)
        documents: list[YamlDocument] = []
        try:
            while loader.check_node():  # it also drops the stream's start, which get_node needs
                node = loader.get_node()
                if node is None:  # pragma: no cover - check_node said there is one
                    break
                written = _Written(node, starts, loader.aliases)
                empty = isinstance(node, yaml.ScalarNode) and (
                    node.start_mark.index == node.end_mark.index
                )  # no content: its mark is whatever follows, the next document or the end
                document = YamlDocument(
                    index=len(documents) + 1,
                    line=written.line(loader.opened if empty else node.start_mark),
                    value=loader.construct_document(node),
                )
                object.__setattr__(document, "_written", written)  # frozen; where its keys are
                documents.append(document)
        finally:
            loader.dispose()
        return documents

    def python(self) -> ast.Module:
        """The file's syntax tree; a syntax error is the rule's raise."""
        return ast.parse(self.text, filename=self.path)


class _Loader(yaml.SafeLoader):
    """A safe loader that keeps the two positions composing a node tree loses."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.opened: yaml.Mark = yaml.Mark("", 0, 0, 0, None, 0)
        """Where the document being composed starts: its ``---``, or its content without one."""
        self.aliases: dict[tuple[int, int], yaml.Mark] = {}
        """Where each sequence item written as an ``*alias`` is, by its sequence's id and index."""

    def compose_document(self) -> yaml.Node | None:
        self.opened = self._next()
        return super().compose_document()

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        # An alias composes to its anchor's node, which is written elsewhere.
        if isinstance(parent, yaml.SequenceNode) and self.check_event(yaml.AliasEvent):
            self.aliases[id(parent), index] = self._next()
        return super().compose_node(parent, index)

    def _next(self) -> yaml.Mark:
        """Where the next event starts."""
        mark: yaml.Mark = self.peek_event().start_mark  # type: ignore[no-untyped-call]
        return mark


@dataclass(frozen=True)
class _Written:
    """Where a document was read from: its root node, and where each line of the file starts."""

    root: yaml.Node
    starts: Sequence[int]
    aliases: Mapping[tuple[int, int], yaml.Mark]
    """The file's ``*alias`` sequence items, as :class:`_Loader` notes them."""

    def line(self, mark: yaml.Mark) -> int:
        """The file's line holding ``mark``, from 1.

        Never the mark's own ``line``: YAML also ends a line at the Unicode
        separators, which an editor, ``File.lines`` and the allow marker don't.
        """
        return line_at(self.starts, mark.index)


@dataclass(frozen=True)
class YamlDocument:
    """One YAML document of a :class:`File`: its value, and the line each key is written on."""

    index: int
    """Its place in the file, from 1: what a ``DocumentLocation`` takes."""
    line: int
    """The line its content starts on, from 1, as ``File.lines`` numbers it; with no
    content, the line of its ``---``."""
    value: Any
    """The document parsed, as :meth:`File.yaml` returns a file's only one."""
    _written: _Written | None = field(default=None, init=False, repr=False, compare=False)
    """What :meth:`File.yaml_documents` read it from; one built by hand has no positions."""

    def line_of(self, *path: str | int) -> int | None:
        """The line the key or item at ``path`` is written on, ``None`` when it names nothing.

        Each step is a mapping's key, as written (``443`` and ``"443"`` name
        the same key), or a sequence's index from 0:
        ``line_of("tasks", 0, "shell")``. No step is the document's own
        line. Where a key is written twice, or merged in with ``<<`` and
        written again, it is the one YAML keeps; a key that only a merge
        brings, and anything under an alias, is where its anchor writes it.
        A sequence's item written as an ``*alias`` is where the alias is.
        """
        written, line = self._written, self.line
        if written is None:
            return None if path else line
        node = written.root
        for step in path:
            if isinstance(node, yaml.MappingNode):
                # Constructing the value flattened every ``<<`` into the
                # mapping, merged keys first: the last match is the kept one.
                found = next(
                    (
                        (key, child)
                        for key, child in reversed(node.value)
                        if isinstance(key, yaml.ScalarNode) and key.value == str(step)
                    ),
                    None,
                )
                if found is None:
                    return None
                key, node = found
                line = written.line(key.start_mark)
            elif (
                isinstance(node, yaml.SequenceNode)
                and isinstance(step, int)
                and 0 <= step < len(node.value)
            ):
                alias = written.aliases.get((id(node), step))
                node = node.value[step]
                line = written.line(alias or node.start_mark)
            else:
                return None
        return line


_UNREADABLE: ContextVar[set[str] | None] = ContextVar("untaped_lint_unreadable", default=None)


def _skipped(path: str) -> None:
    seen = _UNREADABLE.get()
    if seen is not None:
        seen.add(path)


@contextmanager
def unreadable_files() -> Iterator[set[str]]:
    """Collect the paths ``Tree.files`` skipped as not UTF-8 while the block runs.

    The engine wraps its dispatch in it; provider calls copy the context, so
    the one set is shared with every rule run in the block.
    """
    seen: set[str] = set()
    token = _UNREADABLE.set(seen)
    try:
        yield seen
    finally:
        _UNREADABLE.reset(token)


class ScaffoldOutcome(OutcomeRecord, TargetRecord):
    """One file ``lint new`` wrote (``created``, ``updated``) or would write (``planned``)."""


def target_of(item: File | InstalledPlugin) -> str:
    """A finding's target for the subjects lint owns: a file's path, a plugin's name."""
    return item.path if isinstance(item, File) else item.name


def location_text(location: Location | None) -> str:
    """How a location reads in a table: ``path:line:col``, ``path#index`` or the id."""
    return "" if location is None else location.table_text()


def public(key: str, finding: Finding) -> Finding:
    """``finding`` under its public id ``<key>.<id>``, issued by ``key`` unless a provider was."""
    source = finding.source or Source(plugin=key, kind=declared_kind(Finding))
    return finding.model_copy(update={"rule": f"{key}.{finding.rule}", "source": source})


def declared_kind(model: type[BaseModel]) -> str:
    """The kind composition gave ``model``, spelled only to write a record: lint's one place."""
    kind = kind_of(model)
    if kind is None:
        raise TypeError(f"{model.__qualname__} declares no kind")
    return kind
