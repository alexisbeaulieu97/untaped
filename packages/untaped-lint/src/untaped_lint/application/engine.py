"""One lint run: Conventions first, then every provider, answers turned into rows.

``InstalledPlugin`` records go to :class:`Conventions` directly, before any
``gather``: it composes, which no contract method may. Then the rule modules
of the run's lint files (``.untaped/lint.yml`` and each ``--with``) are
composed as one plugin per key, the providers' rule tables are gathered
once, ids prefixed with each provider's plugin, the ``readers:`` turn files
into records, and each record is asked of the providers whose rules read its
model; the repository's ``Tree`` is built only when a rule reads it. A
provider that did not check never reads as a pass: each failure, invalid
row, raise or skip other than ``not-configured`` is one failure row. A
finding whose line carries ``# untaped: allow`` for its rule is dropped,
whoever made it: its ``FileLocation`` is read from the tree root, or as an
absolute path. Lint's own findings in a run with no tree root (records
piped in, ``assert_clean``) are written from the working directory, so
that is where theirs is read from.

The ``Tree`` is the repository's, so the repository says who reads it: a
lint file's own keys, and the installed plugins a lint file names under
``plugins:``. An installed plugin nobody names is left out with a note, so
installing one never changes what a run in an unrelated repository reports;
where that leaves a repository with a lint file nothing to lint, the note is
the run's warning instead.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

from untaped.sdk import (
    ConfigError,
    ErrorCategory,
    Failure,
    InstalledPlugin,
    Record,
    Source,
    kind_of,
    plural,
)
from untaped.sdk.contracts import Errored, NoProviderReady, Ok, Reason, Skipped, gather, providing
from untaped.sdk.testing import PluginCandidate
from untaped_lint.application.hints import new_line, rules_hint, rules_line, select_hint
from untaped_lint.application.modules import load, rule_imports
from untaped_lint.application.repo_file import RepoFile
from untaped_lint.application.rules import Linter, Rules, TreeReader
from untaped_lint.application.tree_paths import tree_paths
from untaped_lint.domain.allow import allowed_names
from untaped_lint.domain.glob import matches
from untaped_lint.domain.lines import split_lines
from untaped_lint.domain.report import Report
from untaped_lint.domain.selection import MARKER, Resolver, Selection, Suppression
from untaped_lint.providers.conventions import (
    KEY,
    UNCHECKED,
    UNREADABLE,
    Conventions,
    installed,
)
from untaped_lint.records import (
    RULE_ID,
    FileLocation,
    Finding,
    Rule,
    Tree,
    declared_kind,
    public,
    unreadable_files,
)

_BARE = re.compile(RULE_ID)
_NOTHING = (
    "nothing to lint here: run it in a plugin repository, a repository with "
    ".untaped/lint.yml, or pipe records with --stdin"
)


@dataclass(frozen=True)
class Options:
    """What a run reports: the selection as typed, ``strict`` aside (the exit reads it)."""

    select: tuple[str, ...] = ()
    ignore: tuple[Suppression, ...] = ()
    paths: tuple[str, ...] = ()
    only: tuple[str, ...] = ()
    exact: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()


@dataclass
class _Providers:
    """The providers' rule tables, by plugin, and who reads each kind."""

    rules: dict[str, Rule] = field(default_factory=dict)
    """Every loaded rule by public id, Conventions' included."""
    declared: dict[str, set[str]] = field(default_factory=dict)
    """Each provider's bare ids."""
    readers: dict[str, list[str]] = field(default_factory=dict)
    """The plugins whose rules read each kind, as their rules spell it."""
    known: set[str] = field(default_factory=set)
    """Every plugin that fills ``Linter``, whether or not its rules loaded."""

    def reading(self, model: type[BaseModel]) -> list[str]:
        """The plugins whose rules read ``model``."""
        kind = kind_of(model)
        return self.readers.get(kind, []) if kind is not None else []


@dataclass
class _Composed:
    """One run's rules: the providers', and what the lint files say of them."""

    providers: _Providers
    files: list[RepoFile]
    hosts: frozenset[str] = frozenset()
    """The lint files' own keys."""
    findings: list[tuple[Finding, Path]] = field(default_factory=list)
    """``rule-imports`` findings, each with the root of the file whose module it is in:
    where its path is written from."""

    def applied(self) -> list[str]:
        """The plugins whose ``Tree`` rules run: the files' keys and the ``plugins:`` named."""
        named = {name for file in self.files for name in file.plugins}
        return [each for each in self.providers.reading(Tree) if each in self.hosts | named]

    def left_out(self) -> dict[str, int]:
        """How many ``Tree`` rules each installed plugin has that no lint file names."""
        kind, applied = kind_of(Tree), self.applied()
        return {
            plugin: sum(
                self.providers.rules[f"{plugin}.{each}"].reads == kind
                for each in self.providers.declared[plugin]
            )
            for plugin in self.providers.reading(Tree)
            if plugin not in applied
        }

    def readers(self) -> dict[str, tuple[Path, tuple[str, ...]]]:
        """Each ``readers:`` key's globs from every file, and the file that names it first."""
        merged: dict[str, tuple[Path, tuple[str, ...]]] = {}
        for file in self.files:
            for key, globs in file.readers.items():
                path, held = merged.get(key, (file.path, ()))
                merged[key] = (path, tuple(dict.fromkeys([*held, *globs])))
        return merged


def loaded_rules(
    report: Report | None = None,
    *,
    repo: RepoFile | None = None,
    added: Sequence[RepoFile] = (),
    candidates: Sequence[PluginCandidate] | None = None,
) -> dict[str, Rule]:
    """Every rule a run would load, by public id: lint's own, the lint files', each provider's."""
    report = report if report is not None else Report()
    with _composed(_files(repo, added), report, candidates) as composed:
        return composed.providers.rules


def listed_rules(
    report: Report,
    *,
    repo: RepoFile | None = None,
    added: Sequence[RepoFile] = (),
    plugin_repository: bool | None,
    candidates: Sequence[PluginCandidate] | None = None,
) -> list[Rule]:
    """Every loaded rule under its public id, with whether a run here applies it.

    A rule over the files applies when a lint file carries or names its
    plugin, one over an installed plugin when the directory is a plugin
    repository (``plugin_repository``, ``None`` where that can't be told);
    a rule over other records runs on whatever records it is given, so it
    says neither. ``unreadable-file`` is a plugin's files' rule and the
    repository's files' too, so it applies wherever a run reads either.
    """
    files = _files(repo, added)
    with _composed(files, report, candidates) as composed:
        applied = composed.applied()
        reads_files = bool(applied or composed.readers())  # when a run builds the tree
        applies: dict[str, bool | None] = {
            kind_of(InstalledPlugin) or "": plugin_repository,
        }
        rows: list[Rule] = []
        for public_id, each in sorted(composed.providers.rules.items()):
            plugin = public_id.split(".", 1)[0]
            here: bool | None
            if public_id == f"{KEY}.{UNREADABLE.id}" and reads_files:
                here = True
            elif each.reads != kind_of(Tree):
                here = applies.get(each.reads)
            elif plugin == KEY:  # rule-imports: the files' own rule modules
                here = any(file.rules for file in files)
            else:
                here = plugin in applied
            rows.append(each.model_copy(update={"id": public_id, "applies": here}))
        return rows


def _files(repo: RepoFile | None, added: Sequence[RepoFile]) -> list[RepoFile]:
    return [*([repo] if repo is not None else []), *added]


def run(
    subjects: Iterable[Record],
    options: Options = Options(),  # noqa: B008 - frozen
    *,
    findings: Iterable[Finding] = (),
    candidates: Sequence[PluginCandidate] | None = None,
    repo: RepoFile | None = None,
    added: Sequence[RepoFile] = (),
    tree_root: Path | None = None,
) -> Report:
    """Lint ``subjects``; ``findings`` are ones already made (public ids), selected likewise.

    ``candidates`` replaces entry-point discovery. ``repo`` is the
    repository's lint file, if any, and ``added`` the files read on top of
    it; ``tree_root`` is where the ``Tree`` (and the readers' files) come
    from, when the run lints a directory.
    """
    report = Report()
    subjects = list(subjects)
    files = _files(repo, added)
    # Each finding with where its path is written from: a record's from the tree root,
    # lint's own from the working directory in a run without one, a file's from its own.
    origin = tree_root if tree_root is not None else Path.cwd()
    own, allowed = _conventions(subjects, candidates, origin)
    raw: list[tuple[Finding, Path | None]] = [
        *((each, tree_root) for each in findings),
        *((each, origin) for each in own),
    ]
    marked: list[tuple[Finding, Path]] = []
    with _composed(files, report, candidates) as composed:
        providers = composed.providers
        # Built before anything is read: a --select naming no rule stops here.
        resolver = Resolver(providers.rules)
        selection = Selection.build(
            resolver,
            select=options.select,
            ignore=options.ignore,
            paths=options.paths,
            only=options.only,
            exact=options.exact,
            locations=options.locations,
            unchecked=UNCHECKED,
        )
        marked.extend(_from_tree(each, root, tree_root) for each, root in composed.findings)
        tree = None
        tree_readers, readers = composed.applied(), composed.readers()
        if tree_root is not None and (tree_readers or readers):
            tree = _tree(tree_root, files)
        with unreadable_files() as skipped:
            if tree is not None:
                subjects.extend(_read(tree, readers, report))
            raw.extend((each, tree_root) for each in _dispatch(subjects, providers, report))
            if tree is not None and tree_readers:
                asked = _ask(tree, tree_readers, providers, report)
                marked.extend((each, Path(tree.root)) for each in asked)
        if tree is not None:
            marked.extend((_unreadable(path), Path(tree.root)) for path in sorted(skipped))
        left_out = [
            f"{plugin} has {plural(count, 'rule')} for a repository's files, not applied "
            f"here: name {plugin} under plugins: in .untaped/lint.yml"
            for plugin, count in (composed.left_out().items() if tree_root is not None else ())
        ]
    if not subjects and tree is None and not raw and not marked:
        if files and left_out:  # the one reason nothing ran: said once, as the run's warning
            report.warnings.append(f"nothing to lint here: {'; '.join(left_out)}")
            left_out = []
        else:
            report.warnings.append(
                _NOTHING
                if not files
                else "nothing to lint here: no installed rule reads the repository's files; "
                f"write one with `{new_line()}`"
            )
    report.notes.extend(left_out)
    hidden: dict[str, int] = {}
    # Lint's file rules read their line's marker themselves, as they read the file.
    if by_file_rules := sum(selection.reports(each) for each in allowed):
        hidden[MARKER] = by_file_rules
    for each, root in (*raw, *marked):
        if not selection.reports(each):
            continue  # narrowed out, so nothing hid it and its line's marker is not read
        source = MARKER if _allowed(each, root, resolver) else selection.ignored_by(each)
        if source is None:
            report.findings.append(each)
        else:
            hidden[source] = hidden.get(source, 0) + 1
    report.warnings.extend(resolver.warnings)
    # In the order the lists are read, a line's marker last.
    sources = dict.fromkeys([*(each.source for each in options.ignore), MARKER])
    report.ignored = {source: hidden[source] for source in sources if source in hidden}
    return report


def _conventions(
    subjects: list[Record], candidates: Sequence[PluginCandidate] | None, root: Path
) -> tuple[list[Finding], list[Finding]]:
    """Conventions' findings for each ``InstalledPlugin`` subject, before gathering.

    Their paths are written from ``root``: the run's tree root, or the
    working directory when it has none. The second list holds the
    violations a line's marker hid from the file rules, which report none.
    """
    found: list[Finding] = []
    allowed: list[Finding] = []
    plugins: list[InstalledPlugin] | None = None
    for plugin in subjects:
        if type(plugin) is not InstalledPlugin:
            continue
        if plugins is None:
            plugins = installed(candidates)
        rows = Conventions().findings(
            plugin, candidates=candidates, plugins=plugins, root=root, allowed=allowed
        )
        found.extend(public(KEY, each) for each in rows)
    return found, [public(KEY, each) for each in allowed]


def _dispatch(subjects: list[Record], providers: _Providers, report: Report) -> list[Finding]:
    """Each subject asked of the providers reading its model; a model nobody reads warns once."""
    found: list[Finding] = []
    unread: set[str] = set()
    for subject in subjects:
        readers = providers.reading(type(subject))
        if readers:
            found.extend(_ask(subject, readers, providers, report))
        elif type(subject) is not InstalledPlugin:
            kind = kind_of(type(subject)) or type(subject).__qualname__
            if kind not in unread:
                unread.add(kind)
                report.warnings.append(
                    f"no installed rule reads {kind} records; see `{rules_line()}`"
                )
    return found


@contextmanager
def _composed(
    files: list[RepoFile], report: Report, candidates: Sequence[PluginCandidate] | None
) -> Iterator[_Composed]:
    """The lint files' rule hosts composed beside the installed providers, rules loaded."""
    declared: dict[str, Path] = {}
    for file in files:
        for key in file.rules:
            if key in declared:
                raise ConfigError(
                    f"{file.path}: linters.{key} is also declared by {declared[key]}; one lint "
                    "file holds a key's rules",
                    category="invalid",
                )
            declared[key] = file.path
    hosts: dict[str, type[Rules]] = {}
    found: list[tuple[Finding, Path]] = []
    for file in files:
        loaded = load(file)
        report.failures.extend(loaded.failures)
        hosts.update(loaded.hosts)
        found.extend((public(KEY, each), file.root) for each in loaded.findings)
    offered = {key: (host,) for key, host in hosts.items()}
    composing = providing(offered, candidates=candidates) if offered else nullcontext()
    with composing:
        providers = _load(report)
        for file in files:
            for name in file.plugins:
                if name in hosts or name not in providers.known:
                    raise ConfigError(
                        f"{file.path}: plugins: no installed plugin {name!r} has lint rules; "
                        f"`{rules_line()}` lists each installed plugin's"
                    )
        yield _Composed(providers, files, frozenset(hosts), found)


def _from_tree(finding: Finding, root: Path, tree_root: Path | None) -> tuple[Finding, Path]:
    """A rule module's finding and where its path is written from: the tree root, when there is one.

    Loading writes the path from its lint file's ``root``, which is the
    tree's for the repository's own file. A file read with ``--config`` or
    ``--with`` has its own, so its modules are placed again: from the tree
    root, or absolute outside it.
    """
    location = finding.location
    if tree_root is None or not isinstance(location, FileLocation):
        return finding, root
    module = root / location.path
    try:
        path = module.relative_to(tree_root.resolve()).as_posix()
    except ValueError:
        path = module.as_posix()
    update = {"target": path, "location": location.model_copy(update={"path": path})}
    return finding.model_copy(update=update), tree_root


def _tree(root: Path, files: list[RepoFile]) -> Tree:
    root = root.resolve()
    left_out = [pattern for file in files for pattern in file.left_out(root)]
    paths = tuple(
        path for path in tree_paths(root) if not any(matches(pattern, path) for pattern in left_out)
    )
    return Tree(root=root, paths=paths)


def _read(
    tree: Tree, readers: dict[str, tuple[Path, tuple[str, ...]]], report: Report
) -> list[Record]:
    """The records each ``readers:`` entry reads from the files its globs match."""
    found: list[Record] = []
    for key, (path, globs) in readers.items():
        narrowed = tree.model_copy(
            update={"paths": tuple(p for p in tree.paths if any(matches(g, p) for g in globs))}
        )
        try:
            answers = gather(TreeReader.read, plugins=[key])(narrowed)
        except NoProviderReady:
            raise ConfigError(
                f"{path}: readers.{key}: no plugin {key!r} reads files into records; "
                f"install untaped[{key}], or name a plugin that fills TreeReader "
                f"(`untaped plugin list` shows what is installed)"
            ) from None
        for answer in answers:
            if not isinstance(answer, Ok):
                _not_checked(answer, report, rules=None)
                continue
            for row in answer.invalid:
                report.failures.append(_failure(answer.plugin, "invalid-item", row))
            found.extend(answer.value)
    return found


def _unreadable(path: str) -> Finding:
    return public(
        KEY,
        Finding(
            rule=UNREADABLE.id,
            severity=UNREADABLE.severity,
            target=path,
            message="this file is not UTF-8, so no rule read it",
            location=FileLocation(path=path),
        ),
    )


def _allowed(finding: Finding, root: Path | None, resolver: Resolver) -> bool:
    """Whether the source line of ``finding`` carries ``# untaped: allow`` for its rule.

    A relative path is read from ``root``; without one it has no base, so
    the marker is not looked for (the working directory is never guessed).
    """
    location = finding.location
    if not isinstance(location, FileLocation) or location.line is None:
        return False
    path = Path(location.path)
    if not path.is_absolute():
        if root is None:
            return False
        path = root / path
    try:
        lines = split_lines(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError:
        return False
    if not 1 <= location.line <= len(lines):
        return False
    names = allowed_names(lines[location.line - 1])
    return any(finding.rule in resolver.resolve(name) for name in sorted(names))


def _load(report: Report) -> _Providers:
    own = Source(plugin=KEY, kind=declared_kind(Rule))
    providers = _Providers(
        rules={
            f"{KEY}.{rule.id}": rule.model_copy(update={"source": own})
            for rule in (*Conventions().rules(), rule_imports())
        }
    )
    try:
        answers = gather(Linter.rules)()
    except NoProviderReady as exc:
        for plugin, ready in sorted(exc.not_ready.items()):
            report.warnings.append(f"{plugin}'s rules did not run: {ready.reason}")
        for plugin, reason in sorted(exc.quarantined.items()):
            report.failures.append(_failure(plugin, "quarantined", reason, ErrorCategory.CONFIG))
        providers.known.update(exc.not_ready, exc.quarantined)
        return providers
    for answer in answers:
        providers.known.add(answer.plugin)
        if isinstance(answer, Ok):
            _declare(answer.plugin, answer.value, providers, report)
            for row in answer.invalid:  # a malformed rule is dropped, its plugin's others kept
                report.failures.append(
                    _failure(answer.plugin, "invalid-item", row, lead="malformed rule was dropped")
                )
        else:
            _not_checked(answer, report, rules=None)
    return providers


def _declare(plugin: str, declared: list[Rule], providers: _Providers, report: Report) -> None:
    rules = [rule for rule in declared if _BARE.match(rule.id)]  # the engine prefixes
    for each in [rule for rule in declared if not _BARE.match(rule.id)]:
        report.failures.append(
            _failure(
                plugin,
                "invalid-item",
                f"{each.id!r} is not a bare id; the run prefixes {plugin}",
                lead="malformed rule was dropped",
            )
        )
    ids = {rule.id for rule in rules}
    if plugin == KEY:
        report.failures.append(
            _failure(plugin, "reserved-key", f"{KEY} is lint's own key; its rules were not loaded")
        )
        return
    if len(ids) < len(rules):
        report.failures.append(
            _failure(plugin, "duplicate-id", "two of its rules share an id", ErrorCategory.INVALID)
        )
        return
    providers.declared[plugin] = ids
    for each in rules:
        providers.rules[f"{plugin}.{each.id}"] = each
        readers = providers.readers.setdefault(each.reads, [])
        if plugin not in readers:
            readers.append(plugin)


def _ask(
    subject: Record, readers: list[str], providers: _Providers, report: Report
) -> list[Finding]:
    found: list[Finding] = []
    for answer in gather(Linter.findings, plugins=readers)(subject):
        if not isinstance(answer, Ok):
            _not_checked(answer, report, rules=len(providers.declared.get(answer.plugin, ())))
            continue
        declared = providers.declared.get(answer.plugin, set())
        for row in answer.invalid:
            report.failures.append(
                _failure(answer.plugin, "invalid-item", row, details={"rules": 1})
            )
        for each in answer.value:
            public_id = f"{answer.plugin}.{each.rule}"
            if each.rule not in declared:
                report.failures.append(
                    _failure(
                        answer.plugin,
                        "undeclared-rule",
                        f"a finding names {each.rule!r}, which its rules() does not declare",
                    )
                )
            elif each.error is not None:
                report.failures.append(
                    each.error.model_copy(
                        update={
                            "item": public_id,
                            "hint": select_hint(public_id),
                            "details": {**each.error.details, "reason": "raised", "rules": 1},
                        }
                    )
                )
            else:
                found.append(public(answer.plugin, each))
    return found


def _not_checked(answer: Errored | Skipped, report: Report, *, rules: int | None) -> None:
    details = {} if rules is None else {"rules": rules}
    if isinstance(answer, Errored):
        failure = Failure.from_exception(answer.error)
        report.failures.append(
            failure.model_copy(
                update={
                    "item": answer.plugin,
                    "hint": failure.hint or rules_hint(),
                    "details": {**failure.details, "reason": answer.reason or "failed", **details},
                }
            )
        )
    elif answer.reason == Reason.not_configured:
        report.warnings.append(f"{answer.plugin}'s rules did not run: {answer.detail}")
    else:
        report.failures.append(
            _failure(answer.plugin, answer.reason, answer.detail, details=details)
        )


def _failure(
    plugin: str,
    reason: str,
    detail: str,
    category: ErrorCategory = ErrorCategory.FAILED,
    *,
    details: dict[str, int] | None = None,
    lead: str = "rules did not run",
) -> Failure:
    return Failure(
        category=category,
        system=plugin,
        item=plugin,
        message=f"{plugin}'s {lead}: {reason}: {detail}",
        hint=rules_hint(),
        details={"reason": reason, **(details or {})},
    )
