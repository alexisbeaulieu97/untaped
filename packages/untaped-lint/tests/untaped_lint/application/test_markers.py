"""``# untaped: allow`` hides a finding at its line, whichever kind of rule made it."""

from __future__ import annotations

from pathlib import Path

import pytest

from lint_fake_records import Linttest, Widget
from lint_fakes import Locating, NoteRules, Pointing
from lint_test_support import Site
from lint_test_support import run as cli
from untaped.sdk import InstalledPlugin, Record
from untaped.sdk.contracts import Provider
from untaped.sdk.testing import PluginCandidate, compose_with, install
from untaped_lint.api import Tree, TreeReader
from untaped_lint.plugin import LintPlugin
from untaped_lint.testing import assert_clean, run

pytestmark = pytest.mark.usefixtures("fresh_composition")


class PathWidgets(TreeReader, Provider):
    """Reads each file it is handed into a ``Widget`` named by the file's path."""

    def read(self, tree: Tree) -> list[Record]:
        return [Widget(name=file.path) for file in tree.files()]


def _root(tmp_path: Path, files: dict[str, str]) -> Path:
    (tmp_path / ".git").mkdir()
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def _targets(root: Path | None, *names: str) -> list[str]:
    with install(LintPlugin, Linttest, providers={"acme": [Locating]}).running():
        report = run([Widget(name=name) for name in names], root=root)
    return [each.target for each in report.findings]


def test_a_record_rule_s_finding_on_a_marked_line_is_hidden(tmp_path: Path) -> None:
    root = _root(
        tmp_path,
        {
            "a.yml": "x: 1  # untaped: allow acme.first-line\n",
            "b.yml": "x: 1  # untaped: allow first-line\n",
            "c.yml": "x: 1\n",
        },
    )
    assert _targets(root, "a.yml", "b.yml", "c.yml") == ["c.yml"]


def test_a_marker_for_another_rule_hides_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path, {"a.yml": "x: 1  # untaped: allow acme.other\n"})
    assert _targets(root, "a.yml") == ["a.yml"]


def test_an_absolute_path_is_read_as_it_is(tmp_path: Path) -> None:
    marked = tmp_path / "elsewhere" / "a.yml"
    marked.parent.mkdir()
    marked.write_text("x: 1  # untaped: allow acme.first-line\n", encoding="utf-8")
    assert _targets(None, marked.as_posix()) == []


def test_a_relative_path_has_no_base_without_a_tree_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, {"a.yml": "x: 1  # untaped: allow acme.first-line\n"})
    monkeypatch.chdir(root)  # the working directory is never the base
    assert _targets(None, "a.yml") == ["a.yml"]


def test_a_finding_about_a_file_that_is_gone_is_kept(tmp_path: Path) -> None:
    assert _targets(_root(tmp_path, {}), "gone.yml") == ["gone.yml"]


def test_a_reader_s_records_take_the_marker_too(tmp_path: Path) -> None:
    root = _root(
        tmp_path,
        {
            ".untaped/lint.yml": "version: 1\nname: house\nreaders:\n  widgets: ['specs/*.yml']\n",
            "specs/a.yml": "x: 1  # untaped: allow acme.first-line\n",
            "specs/b.yml": "x: 1\n",
        },
    )
    providers = {"acme": [Locating], "widgets": [PathWidgets]}
    with install(LintPlugin, Linttest, providers=providers).running():
        report = run(root=root)
    assert [each.target for each in report.findings] == ["specs/b.yml"]


def test_a_marker_naming_no_rule_warns_only_where_its_finding_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(
        tmp_path,
        {
            ".untaped/lint.yml": "version: 1\nname: house\nplugins: [acme]\n",
            "notes/a.txt": "TODO  # untaped: allow acme.gone\n",
            "notes/b.txt": "TODO\n",
        },
    )
    monkeypatch.chdir(root)
    warning = "`acme.gone`: no installed rule"
    assert warning in cli([], providers={"acme": [NoteRules]}).stderr
    narrowed = cli(["notes/b.txt"], providers={"acme": [NoteRules]})
    assert warning not in narrowed.stderr  # PATHS left that line's finding out
    assert "lint: 1 error, 0 warnings\n" in narrowed.stderr


@pytest.mark.parametrize("other", ["\x0c", "\x0b", "\u2028", "\x85"])
def test_a_marker_s_line_is_counted_as_an_editor_counts_it(tmp_path: Path, other: str) -> None:
    """Only a newline ends a line: a form feed, say, is a character of its line."""
    marked = f"x: 1\n{other}\ny: 2  # untaped: allow acme.at-line\nz: 3\n"
    root = _root(tmp_path, {"a.yml": marked, "crlf.yml": marked.replace("\n", "\r\n")})
    names = ["a.yml:3", "a.yml:4", "crlf.yml:3", "crlf.yml:4"]
    with install(LintPlugin, Linttest, providers={"acme": [Pointing]}).running():
        report = run([Widget(name=name) for name in names], root=root)
    assert [each.target for each in report.findings] == ["a.yml:4", "crlf.yml:4"]


# --- lint's own findings, in a run with no tree root ---------------------------

_DEMO = [
    PluginCandidate(distribution="untaped-demo", name="demo", target="untaped_demo.plugin:Demo")
]


def _demo(marker: str) -> dict[str, str]:
    """A plugin whose one finding, ``lint.settings-naming``, is on a line ending in ``marker``."""
    return {
        "untaped_demo/__init__.py": '"""Demo plugin."""\n',
        "untaped_demo/errors.py": '"""Demo errors."""\n',
        "untaped_demo/plugin.py": f'''
            """The demo plugin class."""

            from __future__ import annotations

            from pathlib import Path

            from pydantic import BaseModel, ConfigDict

            from untaped.sdk import Plugin


            class DemoSettings(BaseModel):
                """Demo profile settings."""

                model_config = ConfigDict(frozen=True)

                cache: Path | None = None{marker}


            class Demo(Plugin):
                """Demo commands."""

                settings = DemoSettings
            ''',
    }


def test_a_plugin_s_unmarked_finding_fails_assert_clean(site: Site) -> None:
    site(_demo(""))
    with pytest.raises(AssertionError, match=r"lint\.settings-naming"):
        assert_clean("demo", candidates=_DEMO)


@pytest.mark.parametrize("start", [".", "untaped_demo", "../elsewhere"])
def test_lint_s_own_finding_takes_its_marker_wherever_the_run_starts(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """Its path is written from the working directory, so that is where it is read from."""
    root = site(_demo("  # untaped: allow settings-naming"))
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(root / start)
    assert_clean("demo", candidates=_DEMO)


def _demo_report(root: Path, **selection: list[str]) -> dict[str, int]:
    plugin = InstalledPlugin(
        name="demo",
        status="ready",
        distribution="untaped-demo",
        version="0.1.0",
        package="untaped_demo",
        source_dir=root / "untaped_demo",
    )
    with compose_with("lint"):
        report = run([plugin], candidates=_DEMO, **selection)
    assert report.findings == []
    return report.ignored


def test_a_marker_lint_s_file_rules_honour_is_counted_as_any_other(site: Site) -> None:
    """One read by the engine (settings-naming) and one by the rule as it reads the file (print)."""
    tool = '''
        """A demo tool."""

        print("demo")  # untaped: allow print
        '''
    root = site({**_demo("  # untaped: allow settings-naming"), "untaped_demo/tool.py": tool})
    assert _demo_report(root) == {"# untaped: allow": 2}
    assert _demo_report(root, ignore=["lint.print"]) == {"# untaped: allow": 2}
    assert _demo_report(root, select=["lint.settings-naming"]) == {"# untaped: allow": 1}
