"""Lint's own plugin linter: core's composed checks and the file rules, as findings.

Core keeps the checks only the composed root can answer behind one door,
:func:`untaped.sdk.testing.check_plugin`, which returns rows with check names
and a status; this module turns them into findings (``fail`` an error,
``warn`` a warning). The rules that read only the plugin's files live here.
The engine calls :class:`Conventions` directly, before it asks any provider:
``check_plugin`` composes, and no contract method may.

Every id is in :data:`DECLARED`, so ``untaped lint rules`` lists what ran.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from untaped.sdk import InstalledPlugin, UsageError, installed_plugins
from untaped.sdk.contracts import providing
from untaped.sdk.testing import PluginCandidate, PluginCheck, check_plugin
from untaped_lint.errors import UnreadableSourceError
from untaped_lint.infrastructure.files import Allowed, SourceFile, allowed_violations, source_files
from untaped_lint.providers.conventions.blob_reader import blob_reader_violations
from untaped_lint.providers.conventions.deprecations import deprecation_violations
from untaped_lint.providers.conventions.imports import import_boundary_violations
from untaped_lint.providers.conventions.layering import layering_violations
from untaped_lint.providers.conventions.messages import message_violations
from untaped_lint.providers.conventions.process_boundary import process_boundary_violations
from untaped_lint.providers.conventions.store_format import store_format_violations
from untaped_lint.providers.conventions.structure import structure_source_violations
from untaped_lint.providers.conventions.terminal_boundary import terminal_boundary_violations
from untaped_lint.providers.conventions.uses import uses_violations
from untaped_lint.records import FileLocation, Finding, Rule, Severity, declared_kind

KEY = "lint"
"""The key of every Conventions id: ``lint.error-case``."""

_TABLE: tuple[tuple[str, Severity, str], ...] = (
    # The composed checks: names, requirements, the help tree, guides, marks, structure.
    ("plugin-name", "error", "A plugin's distribution and import package are named after it."),
    ("requirement-floor", "error", "A plugin requires untaped and other plugins by floors only."),
    ("command-name", "error", "Command and group names are kebab-case."),
    ("reserved-short", "error", "A reserved short flag keeps its core meaning."),
    ("ambiguous-short", "error", "A short flag means one thing within a plugin."),
    ("reserved-panel", "error", "No help panel is named after one of core's panels."),
    ("unkeyed-panel", "error", "A plugin's own help panel has a sort key below 100."),
    ("example-command", "error", "A command docstring's Examples command lines parse."),
    ("guide-link", "error", "Each untaped docs page a guide quotes exists."),
    ("guide-command", "error", "Each other untaped command a guide quotes parses."),
    ("guide-yaml", "error", "A guide's yaml KIND block validates against the kind's model."),
    ("map-line", "error", "A plugin's lines on the overview are at most 120 characters."),
    ("hand-typed-mark", "error", "Experimental and Deprecated lines come from marks, not help."),
    ("wrong-deprecated", "error", "Settings deprecate with deprecated() alone."),
    ("nested-mark", "error", "No mark sits under a mark that makes it redundant."),
    ("bad-replacement", "error", "A deprecation's replacement resolves and is not deprecated."),
    ("undated-deprecation", "error", "Every deprecation names the major that removes it."),
    ("untyped-deprecation", "error", "A deprecated SDK callable also carries warnings.deprecated."),
    ("deprecation-text", "error", "An SDK callable's warnings.deprecated is its mark's, typed."),
    ("exception-base", "error", "A plugin's exceptions derive from UntapedError."),
    ("exception-name", "error", "A plugin's exception classes end in Error."),
    ("error-system", "error", "A plugin's error classes name the system responsible."),
    ("protocol-location", "error", "Ports (Protocols) live in a ports module."),
    ("port-adapter-clash", "error", "A port and an adapter never share a name."),
    ("settings-not-frozen", "error", "Settings models are frozen."),
    ("settings-naming", "error", "Setting names follow the naming rules (_dir, _path, parallel)."),
    ("settings-renames", "error", "Renamed setting keys are declared consistently."),
    ("uses-deprecated", "warning", "A plugin imports and fills no deprecated name."),
    # The file rules: stderr wording, structure, layering, boundaries and stores, read from files.
    ("echo-error", "error", "Errors are raised as UntapedError, never echoed."),
    ("echo-warning", "error", "Warnings go through ctx.diag.warning, never echo."),
    ("echo-failed", "error", "Per-item failures go through ctx.diag.failure, never echo."),
    ("warnings-warn", "error", "User warnings go through diagnostics, not warnings.warn."),
    ("capital-warning", "error", "No literal starts with Warning:."),
    ("paren-s", "error", "Plurals use plural(), never a parenthesised s."),
    ("error-case", "error", "Error messages start lowercase and end without a period."),
    ("usage-phrase", "error", "Usage mistakes raise UsageError."),
    ("sys-stdin", "error", "Stdin is read through core's stdin helpers."),
    ("local-plural", "error", "Plurals use core's plural(), not a local helper."),
    ("print", "error", "Stdout goes through Output, stderr through ctx.diag."),
    ("rich-console", "error", "No direct rich Console: print through Output or ctx.diag."),
    ("hand-typed-deprecation", "error", "Deprecation sentences come from marks, not literals."),
    ("mark-on-overload", "error", "A mark sits on the implementation, never on an @overload."),
    ("unwarned-parameter", "error", "A deprecated parameter's function is @deprecated_parameters."),
    ("errors-module", "error", "A plugin keeps its error classes in errors.py."),
    ("private-test-import", "error", "Tests import no private module or name."),
    ("layer", "error", "api.py, settings.py and records.py never import commands/."),
    ("settings", "error", "domain/, application/ and infrastructure/ resolve no settings."),
    ("import-boundary", "error", "A plugin imports core and other plugins only by public modules."),
    ("terminal-boundary", "error", "No prompt_toolkit import: build screens with the SDK."),
    ("process-group", "error", "A child gets its own process group only via untaped.sdk.process."),
    ("signal-handler", "error", "No signal handlers: untaped's entry point owns the signals."),
    ("blob-reader", "error", "Repo store blobs are read through store.prefetched(...).run()."),
    ("store-format", "error", "A database in the plugin's folder is a numbered Dir."),
    ("unreadable-file", "error", "Every file a rule reads is UTF-8; a plugin's Python parses."),
    # The contract checks and the plugin itself.
    ("plugin-not-installed", "error", "A plugin its pyproject.toml declares is installed."),
    ("registration", "error", "The registry accepts every offer a plugin makes."),
    ("quarantined", "error", "Composition accepts the plugin."),
    ("contracts", "error", "An owner's contracts function loads."),
    ("conformance", "error", "Each ready provider passes its owner's conformance checks."),
    ("live", "error", "Each filled method taking no arguments answers with valid items."),
)


@dataclass(frozen=True)
class Declared:
    """One id of the table: its row is built in a run, which names the kind it reads."""

    id: str
    severity: Severity
    summary: str

    def row(self) -> Rule:
        return Rule(
            id=self.id,
            reads=declared_kind(InstalledPlugin),
            severity=self.severity,
            summary=self.summary,
        )


DECLARED: tuple[Declared, ...] = tuple(Declared(*each) for each in _TABLE)
_BY_ID = {each.id: each for each in DECLARED}
UNREADABLE = _BY_ID["unreadable-file"]
"""Also a ``Tree``'s: a file a rule asked for that isn't UTF-8."""

_FILE_WHERE = re.compile(r"^(?P<path>[^\s:]+\.py)(?::(?P<line>\d+))?$")


UNCHECKED = frozenset(
    {f"{KEY}.plugin-not-installed", f"{KEY}.quarantined", f"{KEY}.unreadable-file"}
)
"""Findings meaning rules did not run on the plugin, so a narrowed run still reports them."""


class Conventions:
    """The rules over an ``untaped.installed_plugin`` subject: the engine's own, not a provider."""

    def rules(self) -> list[Rule]:
        return [each.row() for each in DECLARED]

    def findings(
        self,
        plugin: InstalledPlugin,
        *,
        candidates: Sequence[PluginCandidate] | None = None,
        plugins: Sequence[InstalledPlugin] | None = None,
        root: Path | None = None,
        allowed: list[Finding] | None = None,
    ) -> list[Finding]:
        """Every finding for ``plugin``; ``candidates`` replaces entry-point discovery.

        ``plugins`` are every installed plugin's records (:func:`installed`
        builds them once for a run); left out, they are built here. A
        finding's path is written from ``root``, the run's tree root, as
        every ``FileLocation`` is; a run without one (records piped in)
        writes it from the working directory. A file outside either is
        absolute. ``allowed`` takes a finding for each violation the file
        rules left out for its line's ``# untaped: allow``, at the marker's
        line, so a run counts them with the markers it reads itself.
        """
        origin = Path.cwd() if root is None else root
        try:
            rows = check_plugin(plugin.name, candidates=candidates)
        except UsageError:
            return [not_installed(plugin.name)]
        source_dir = None if plugin.source_dir is None else Path(plugin.source_dir)
        tests_dir = None if plugin.tests_dir is None else Path(plugin.tests_dir)
        code = None if source_dir is None else source_dir.parent
        if rows and all(row.check == "registration" for row in rows):
            # Composition refused the plugin (a composed one always has its
            # conventions row): its one row says why; nothing else ran.
            rows = [row.model_copy(update={"check": "quarantined"}) for row in rows]
        found = [
            finding
            for row in rows
            if (finding := _from_row(plugin.name, row, code, origin)) is not None
        ]
        unreadable = any(finding.rule == "unreadable-file" for finding in found)
        if plugin.package is not None and source_dir is not None and not unreadable:
            with allowed_violations() as hidden:
                lines = file_lines(
                    plugin.package,
                    source_dir,
                    plugin=plugin.name,
                    tests_dir=tests_dir,
                    plugins=installed(candidates) if plugins is None else plugins,
                )
            for line in lines:
                tests = line.split("::")[1] == "private-test-import"
                base = tests_dir.parent if tests and tests_dir is not None else code
                found.append(_from_line(plugin.name, line, base, origin))
            # An unreadable file stops the file rules: nothing they found is reported or hidden.
            stopped = any(line.split("::")[1] == UNREADABLE.id for line in lines)
            if allowed is not None and not stopped:
                allowed.extend(_hidden(plugin.name, each, origin) for each in hidden)
        return found


def installed(candidates: Sequence[PluginCandidate] | None = None) -> list[InstalledPlugin]:
    """Every installed plugin's record; composed from ``candidates`` when they are given."""
    if candidates is None:
        return installed_plugins()
    with providing({}, candidates=candidates):
        return installed_plugins()


def file_lines(
    package: str,
    source_dir: Path,
    *,
    plugin: str,
    tests_dir: Path | None = None,
    plugins: Sequence[InstalledPlugin],
) -> list[str]:
    """The file rules' ``<where>::<rule>::<detail>`` lines for ``package`` in ``source_dir``.

    An unreadable file is one ``unreadable-file`` line and the other rules
    don't run. ``plugins`` are every installed plugin's records, which the
    import boundary reads; a ``plugin`` without one there is checked as
    requiring nothing.
    """
    subject = next((each for each in plugins if each.name == plugin), None) or InstalledPlugin(
        name=plugin, status="ready", distribution="", version="", package=package
    )
    try:
        files: list[SourceFile] = list(source_files(source_dir))
        found = [
            *message_violations(source_dir, files),
            *deprecation_violations(source_dir, files),
            *structure_source_violations(package, source_dir, tests_dir=tests_dir),
            *layering_violations(package, source_dir, files),
            *terminal_boundary_violations(source_dir, files),
            *process_boundary_violations(source_dir, files),
            *blob_reader_violations(package, source_dir, files),
            *store_format_violations(plugin, source_dir, files),
            *import_boundary_violations(subject, source_dir, files, plugins=plugins),
            *uses_violations(subject, source_dir, files, plugins=plugins),
        ]
    except UnreadableSourceError as exc:
        where = _relative(exc.path, source_dir.parent)
        return [f"{where}::{UNREADABLE.id}::{exc.reason}"]
    return sorted(found)


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _from_row(plugin: str, row: PluginCheck, base: Path | None, origin: Path) -> Finding | None:
    if row.status == "pass":
        return None
    severity: Severity = "warning" if row.status == "warn" else "error"
    if row.check == "conventions":
        where, _, detail = row.detail.partition(": ")
        return _finding(row.title, plugin, where, detail, severity, base, origin)
    return _finding(row.check, plugin, "", f"{row.title}: {row.detail}", severity, base, origin)


def _from_line(plugin: str, line: str, base: Path | None, origin: Path) -> Finding:
    where, rule, detail = [*line.split("::", 2), "", ""][:3]
    declared = _BY_ID.get(rule)
    severity: Severity = "error" if declared is None else declared.severity
    return _finding(rule, plugin, where, detail, severity, base, origin)


def _finding(
    rule: str,
    plugin: str,
    where: str,
    detail: str,
    severity: Severity,
    base: Path | None,
    origin: Path,
) -> Finding:
    """A finding about ``plugin``; a ``where`` naming a file becomes its location."""
    match = _FILE_WHERE.match(where)
    location = None
    message = f"{where}: {detail}" if where and detail else where or detail
    if match is not None:
        line = match["line"]
        path = _shown(match["path"], base, origin)
        location = FileLocation(path=path, line=None if line is None else int(line))
        declared = _BY_ID.get(rule)
        message = detail or (declared.summary if declared is not None else rule)
    return Finding(rule=rule, severity=severity, target=plugin, message=message, location=location)


def _hidden(plugin: str, allowed: Allowed, origin: Path) -> Finding:
    """The finding a marker hid from a file rule: never reported, counted by the run."""
    declared = _BY_ID.get(allowed.rule)
    return Finding(
        rule=allowed.rule,
        severity="error" if declared is None else declared.severity,
        target=plugin,
        message=allowed.rule if declared is None else declared.summary,
        location=FileLocation(path=_placed(allowed.path, origin), line=allowed.line),
    )


def _shown(path: str, base: Path | None, origin: Path) -> str:
    """``path`` (relative to ``base``) as a finding places it: from ``origin`` when inside it."""
    return path if base is None else _placed(base / path, origin)


def _placed(path: Path, origin: Path) -> str:
    absolute = path.resolve()
    try:
        return absolute.relative_to(origin.resolve()).as_posix()
    except ValueError:
        return absolute.as_posix()


def not_installed(name: str) -> Finding:
    """The finding for plugin ``name``, which nothing in this environment installs."""
    return Finding(
        rule="plugin-not-installed",
        severity="error",
        target=name,
        message=f"{name} is not installed in this environment",
        hint="install the project here, as in `uv pip install -e .`",
    )
