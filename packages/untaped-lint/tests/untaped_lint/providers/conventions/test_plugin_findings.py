"""Conventions' findings for a broken third-party plugin: core's rows and the file rules, mapped."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from lint_test_support import Site
from untaped.sdk import InstalledPlugin
from untaped.sdk.testing import PluginCandidate, PluginCheck, compose_with
from untaped_lint.providers import conventions
from untaped_lint.providers.conventions import Conventions, file_lines
from untaped_lint.records import FileLocation, Finding
from untaped_lint.testing import run

pytestmark = pytest.mark.usefixtures("fresh_composition")

# A print (a file rule), a Protocol outside the ports (core), an api.py that
# imports a command (a file rule) and a distribution not named untaped-<name> (core).
_PLUGIN = {
    "demo_plugin/__init__.py": '"""Demo plugin."""\n',
    "demo_plugin/plugin.py": '''
        """The demo plugin class."""

        from __future__ import annotations

        from pydantic import BaseModel, ConfigDict

        from untaped.sdk import Plugin
        from demo_plugin.commands import Nuke


        class DemoSettings(BaseModel):
            """Demo profile settings."""

            model_config = ConfigDict(frozen=True)


        class Demo(Plugin):
            """Demo commands."""

            settings = DemoSettings
            commands = (Nuke,)
        ''',
    "demo_plugin/errors.py": '"""Demo errors."""\n',
    "demo_plugin/commands/__init__.py": '''
        """Demo commands."""

        from __future__ import annotations

        from untaped.sdk import Command


        class Nuke(Command):
            """Nuke everything."""

            def run(self) -> None:
                print("nuked")
        ''',
    "demo_plugin/api.py": '''
        """Demo's Python API."""

        from demo_plugin.commands import Nuke

        __all__ = ["Nuke"]
        ''',
    "demo_plugin/domain/__init__.py": '"""Demo domain."""\n',
    "demo_plugin/domain/model.py": '''
        """Demo model."""

        from typing import Protocol


        class Store(Protocol):
            """A store."""
        ''',
}
_DEMO = [PluginCandidate(distribution="demo-plugin", name="demo", target="demo_plugin.plugin:Demo")]


def _plugin(site: Path) -> InstalledPlugin:
    return InstalledPlugin(
        name="demo",
        status="ready",
        distribution="demo-plugin",
        version="0.1.0",
        package="demo_plugin",
        source_dir=site / "demo_plugin",
    )


def test_core_rows_and_file_lines_become_findings(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = site(_PLUGIN)
    monkeypatch.chdir(site)
    found = Conventions().findings(_plugin(site), candidates=_DEMO)
    by_rule = {finding.rule: finding for finding in found}
    assert {"plugin-name", "protocol-location", "print", "layer"} <= set(by_rule)
    assert {finding.severity for finding in found} == {"error"}
    assert {finding.target for finding in found} == {"demo"}
    # A file rule's line becomes a location relative to the cwd, its detail the message.
    assert by_rule["print"].location == FileLocation(path="demo_plugin/commands/__init__.py")
    assert by_rule["print"].message == "print()"
    assert by_rule["layer"].location == FileLocation(path="demo_plugin/api.py", line=3)


def test_a_file_outside_the_cwd_is_shown_absolute(site: Site, tmp_path: Path) -> None:
    site = site(_PLUGIN)
    found = Conventions().findings(_plugin(site), candidates=_DEMO)
    [printed] = [finding for finding in found if finding.rule == "print"]
    assert isinstance(printed.location, FileLocation)
    assert printed.location.path == (site / "demo_plugin" / "commands" / "__init__.py").as_posix()


def test_a_run_with_a_tree_root_places_paths_from_it(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = site(_PLUGIN)
    monkeypatch.chdir(site / "demo_plugin")  # a subdirectory of the root
    found = Conventions().findings(_plugin(site), candidates=_DEMO, root=site)
    [layer] = [finding for finding in found if finding.rule == "layer"]
    assert layer.location == FileLocation(path="demo_plugin/api.py", line=3)


def test_a_plugin_not_installed_is_one_finding(site: Site) -> None:
    site = site(_PLUGIN)
    [finding] = Conventions().findings(_plugin(site), candidates=[])
    assert (finding.rule, finding.target) == ("plugin-not-installed", "demo")
    assert finding.hint is not None


def test_an_unreadable_file_is_one_line_and_stops_the_file_rules(site: Site) -> None:
    site = site({**_PLUGIN})
    (site / "demo_plugin" / "broken.py").write_bytes(b"\xff\xfe not utf-8")
    lines = file_lines("demo_plugin", site / "demo_plugin", plugin="demo", plugins=[])
    [line] = lines
    assert line.startswith("demo_plugin/broken.py::unreadable-file::")


def test_an_unreadable_file_is_one_finding_from_the_whole_run(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = site(_PLUGIN)
    monkeypatch.chdir(site)
    (site / "demo_plugin" / "broken.py").write_bytes(b"\xff\xfe not utf-8")
    found = Conventions().findings(_plugin(site), candidates=_DEMO)
    [finding] = found
    assert (finding.rule, finding.message) == ("unreadable-file", "is not UTF-8")
    assert finding.location == FileLocation(path="demo_plugin/broken.py")


def test_a_violation_a_marker_hid_is_handed_over_unless_the_file_rules_stopped(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = '''
        """A demo tool."""

        print("demo")  # untaped: allow print
        '''
    site = site({**_PLUGIN, "demo_plugin/tool.py": tool})
    monkeypatch.chdir(site)
    tests = site / "demo_tests"
    tests.mkdir()
    plugin = _plugin(site).model_copy(update={"tests_dir": tests})
    allowed: list[Finding] = []
    Conventions().findings(plugin, candidates=_DEMO, allowed=allowed)
    assert [(each.rule, each.target, each.location) for each in allowed] == [
        ("print", "demo", FileLocation(path="demo_plugin/tool.py", line=3))
    ]
    # An unreadable test file stops the file rules after the print rule read its marker.
    (tests / "test_bad.py").write_bytes(b"\xff\xfe not utf-8")
    allowed.clear()
    found = Conventions().findings(plugin, candidates=_DEMO, allowed=allowed)
    assert "unreadable-file" in {each.rule for each in found}
    assert allowed == []


@pytest.mark.parametrize("status", ["ready", "quarantined"])
def test_a_plugin_composition_refuses_is_the_quarantined_finding(
    site: Site, status: Literal["ready", "quarantined"]
) -> None:
    """Read from what the check found now, whatever the (maybe stale) record says."""
    site(_PLUGIN)
    broken = PluginCandidate(
        distribution="demo-plugin", name="demo", target="demo_plugin.plugin:Nope"
    )
    record = InstalledPlugin(
        name="demo", status=status, distribution="demo-plugin", version="0.1.0"
    )
    [finding] = Conventions().findings(record, candidates=[broken])
    assert (finding.rule, finding.severity) == ("quarantined", "error")


def test_a_stale_quarantined_record_of_a_plugin_that_composes_keeps_its_rules(
    site: Site,
) -> None:
    site = site(_PLUGIN)
    record = _plugin(site).model_copy(update={"status": "quarantined"})
    rules = {finding.rule for finding in Conventions().findings(record, candidates=_DEMO)}
    assert "quarantined" not in rules
    assert {"plugin-name", "protocol-location"} <= rules


def _row(check: str, title: str, status: str, detail: str) -> PluginCheck:
    return PluginCheck(plugin="demo", check=check, title=title, status=status, detail=detail)


def test_each_row_status_maps_to_a_severity(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _row("conventions", "conventions", "pass", "no violations"),
        _row("live", "rack.item_source.items", "pass", "1 item"),
        _row("live", "rack.item_source.items", "fail", "NotImplementedError"),
        _row("conformance", "rack.item_source", "warn", "an item has no title"),
    ]
    monkeypatch.setattr(conventions, "check_plugin", lambda name, candidates=None: rows)
    plugin = InstalledPlugin(
        name="demo", status="ready", distribution="demo-plugin", version="0.1.0"
    )
    found = Conventions().findings(plugin)
    assert [(each.rule, each.severity, each.message) for each in found] == [
        ("live", "error", "rack.item_source.items: NotImplementedError"),
        ("conformance", "warning", "rack.item_source: an item has no title"),
    ]


def test_a_deprecated_use_is_a_warning_at_its_line(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = (
        "demo_plugin/report.py:3: `untaped.sdk.human_size`, which it imports, is deprecated "
        "and will be removed in 14.0; use `size_text`"
    )
    rows = [_row("conventions", "uses-deprecated", "warn", detail)]
    monkeypatch.setattr(conventions, "check_plugin", lambda name, candidates=None: rows)
    plugin = InstalledPlugin(
        name="demo", status="ready", distribution="demo-plugin", version="0.1.0"
    )
    [found] = Conventions().findings(plugin)
    assert (found.rule, found.severity, found.location) == (
        "uses-deprecated",
        "warning",
        FileLocation(path="demo_plugin/report.py", line=3),
    )


def test_a_narrowed_run_still_reports_an_unreadable_file(site: Site) -> None:
    site = site(_PLUGIN)
    (site / "demo_plugin" / "broken.py").write_bytes(b"\xff\xfe not utf-8")
    with compose_with("lint"):
        report = run([_plugin(site)], select=["lint.print"], candidates=_DEMO)
    assert [each.rule for each in report.findings] == ["lint.unreadable-file"]


_API = '''
    """Demo's Python API."""

    import warnings
    from typing import Annotated, overload

    from untaped.sdk import deprecated

    __all__ = ["drifted", "emit", "pick"]


    @deprecated(removed_in=3)
    @warnings.deprecated("drifted is deprecated")
    def drifted() -> None:
        """Its literal is not its mark's sentence."""


    def emit(kind: Annotated[str, deprecated(removed_in=3)] = "") -> None:
        """A marked parameter nothing warns about."""


    @overload
    @deprecated(removed_in=3)
    def pick(x: int) -> int: ...
    @overload
    def pick(x: str) -> str: ...
    def pick(x):
        """A mark on an overload."""
        return x
    '''


def test_the_deprecation_rules_run_as_lint_ids(site: Site) -> None:
    site = site({**_PLUGIN, "demo_plugin/api.py": _API})
    rules = ["lint.deprecation-text", "lint.unwarned-parameter", "lint.mark-on-overload"]
    with compose_with("lint"):
        report = run([_plugin(site)], select=rules, candidates=_DEMO)
    assert sorted(each.rule for each in report.findings) == [
        "lint.deprecation-text",
        "lint.mark-on-overload",
        "lint.unwarned-parameter",
        "lint.unwarned-parameter",
    ]


def test_the_import_boundary_knows_a_quarantined_candidate_as_a_plugin(site: Site) -> None:
    """The records come from the candidates given, not from what is installed."""
    site = site(_PLUGIN)
    (site / "demo_plugin" / "reach.py").write_text(
        '"""Reaching into another plugin."""\n\n\n'
        "def reach() -> None:\n"
        "    from ghost.domain import x\n",
        encoding="utf-8",
    )
    ghost = PluginCandidate(distribution="untaped-ghost", name="ghost", target="ghost:Plugin")
    with compose_with("lint"):
        report = run([_plugin(site)], select=["lint.import-boundary"], candidates=[*_DEMO, ghost])
    assert [each.message for each in report.findings] == ["imports ghost.domain; use ghost.api"]
