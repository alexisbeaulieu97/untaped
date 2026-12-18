"""``plugins:`` opts a repository in to a plugin's rules over its files; ``--with`` adds a file.

The tests that load a lint file's own rules beside a plugin's call the
engine with ``candidates``: a file's rules are composed beside the
discovered plugins, which ``install`` does not change.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lint_fake_records import Linttest, Widget
from lint_fakes import Acme, Gizmo, NoteRules, Notes, pipe
from lint_test_support import Result, run
from untaped.sdk.testing import PluginCandidate, install, plugin_candidate
from untaped_lint.application import repo_file
from untaped_lint.application.engine import listed_rules
from untaped_lint.application.engine import run as lint
from untaped_lint.domain.report import Report
from untaped_lint.plugin import LintPlugin

NOTE = (
    "acme has 1 rule for a repository's files, not applied here: name acme under plugins: in "
    ".untaped/lint.yml"
)
NAMED = "version: 1\nname: house\nplugins: [acme]\n"
PY = "version: 1\nname: py\nlinters:\n  py:\n    rules: rules\n"

NO_PRINT = '''\
"""No print() in library code."""

from collections.abc import Iterator

from untaped_lint.api import Finding, Tree, finding, rule, target_of


@rule(severity="error")
def no_print(tree: Tree) -> Iterator[Finding]:
    """No print() in library code."""
    for file in tree.files("src/*.py"):
        if "print(" in file.text:
            yield finding(no_print, target_of(file), "print()")
'''


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout holding two notes with a TODO, and the working directory."""
    repository = tmp_path / "repo"
    _write(repository, {"notes/a.txt": "TODO\n", "notes/b.txt": "TODO\n"})
    (repository / ".git").mkdir()
    monkeypatch.chdir(repository)
    return repository


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _lint(*args: str) -> Result:
    return run([*args, "-f", "json"], providers={"acme": [NoteRules], "gizmo": [Gizmo]})


def _found(result: Result) -> list[tuple[str, str]]:
    return [(row["rule"], row["target"]) for row in json.loads(result.stdout or "[]")]


# --- plugins: -----------------------------------------------------------------


def test_a_plugin_s_file_rules_do_not_run_where_no_lint_file_names_it() -> None:
    result = _lint()
    assert result.exit_code == 0, result.stderr
    assert _found(result) == []
    assert NOTE in result.stderr


def test_a_lint_file_that_does_not_name_the_plugin_leaves_its_rules_out(root: Path) -> None:
    _write(root, {".untaped/lint.yml": "version: 1\nname: house\n"})
    result = _lint()
    assert _found(result) == []
    assert NOTE in result.stderr


def test_a_run_with_nothing_else_to_lint_says_it_once_as_its_warning(root: Path) -> None:
    """Not "write a rule" followed by a note that an installed plugin has rules."""
    _write(root, {".untaped/lint.yml": "version: 1\nname: house\n"})
    result = run([], providers={"acme": [NoteRules], "gizmo": [Gizmo]})
    assert result.exit_code == 0, result.stderr
    assert result.stderr == f"warning: nothing to lint here: {NOTE}\nlint: 0 errors, 0 warnings\n"
    quiet = run(["--quiet"], providers={"acme": [NoteRules], "gizmo": [Gizmo]})
    assert quiet.stderr == f"warning: nothing to lint here: {NOTE}\n"  # a warning stays


def test_quiet_hides_the_note() -> None:
    assert "not applied" not in _lint("--quiet").stderr


def test_plugins_names_the_plugins_whose_file_rules_apply(root: Path) -> None:
    _write(root, {".untaped/lint.yml": NAMED})
    result = _lint()
    assert result.exit_code == 3, result.stderr
    assert _found(result) == [("acme.no-todo", "notes/a.txt"), ("acme.no-todo", "notes/b.txt")]
    assert "not applied" not in result.stderr


def test_records_piped_in_say_nothing_of_file_rules() -> None:
    result = run(["--stdin"], input="", providers={"acme": [NoteRules]})
    assert "not applied" not in result.stderr


@pytest.mark.parametrize("name", ["ghost", "house"])
def test_a_name_no_installed_plugin_s_rules_carry_exits_4(root: Path, name: str) -> None:
    _write(root, {".untaped/lint.yml": f"version: 1\nname: house\nplugins: [{name}]\n"})
    result = _lint()
    assert result.exit_code == 4, result.stderr
    assert f"plugins: no installed plugin '{name}' has lint rules" in result.stderr


def test_a_misspelled_plugin_name_is_a_usage_mistake(root: Path) -> None:
    _write(root, {".untaped/lint.yml": "version: 1\nname: house\nplugins: [Not_A_Name]\n"})
    assert _lint().exit_code == 2


# --- --with -------------------------------------------------------------------


def test_with_adds_a_file_to_the_repository_s_own(root: Path, tmp_path: Path) -> None:
    _write(
        root,
        {".untaped/lint.yml": "version: 1\nname: house\nignore: ['acme.no-todo:notes/b.txt']\n"},
    )
    _write(tmp_path, {"shared/team.yml": NAMED})
    result = _lint("--with", str(tmp_path / "shared" / "team.yml"))
    assert _found(result) == [("acme.no-todo", "notes/a.txt")]
    assert "1 error, 0 warnings, 1 ignored" in result.stderr


def test_with_works_where_the_repository_has_no_file(tmp_path: Path) -> None:
    _write(tmp_path, {"shared/team.yml": NAMED})
    result = _lint("--with", str(tmp_path / "shared" / "team.yml"))
    assert _found(result) == [("acme.no-todo", "notes/a.txt"), ("acme.no-todo", "notes/b.txt")]


def _candidates() -> list[PluginCandidate]:
    return [plugin_candidate(each) for each in (LintPlugin, Linttest, Notes)]


@pytest.mark.usefixtures("fresh_composition")
def test_added_files_combine_and_each_keeps_its_own_rules_directory(
    root: Path, tmp_path: Path
) -> None:
    _write(root, {"src/a.py": "print(1)\n"})
    _write(
        tmp_path,
        {
            "shared/team.yml": "version: 1\nname: house\nplugins: [notes]\n",
            "other/py.yml": PY,
            "other/rules/no_print.py": NO_PRINT,
        },
    )
    with install(LintPlugin, Linttest, Notes).running():
        added = [repo_file.read(tmp_path / name) for name in ("shared/team.yml", "other/py.yml")]
        report = lint([], added=added, tree_root=root, candidates=_candidates())
    assert sorted((each.rule, each.target) for each in report.findings) == [
        ("notes.no-todo", "notes/a.txt"),
        ("notes.no-todo", "notes/b.txt"),
        ("py.no-print", "src/a.py"),
    ]
    assert report.notes == []


def test_an_added_file_s_ignores_and_excludes_add_up(root: Path, tmp_path: Path) -> None:
    _write(root, {".untaped/lint.yml": NAMED})
    team = (
        "version: 1\nname: team\nexclude: ['notes/a.txt']\nignore: ['acme.no-todo:notes/b.txt']\n"
    )
    _write(tmp_path, {"shared/team.yml": team})
    result = _lint("--with", str(tmp_path / "shared" / "team.yml"))
    assert _found(result) == []
    assert "0 errors, 0 warnings, 1 ignored" in result.stderr  # a.txt was never read


def test_a_file_given_twice_is_read_once(tmp_path: Path) -> None:
    _write(tmp_path, {"other/py.yml": PY, "other/rules/no_print.py": NO_PRINT})
    path = str(tmp_path / "other" / "py.yml")
    assert _lint("--with", path, "--with", path).exit_code == 0


def test_a_linters_key_two_files_declare_is_refused(root: Path, tmp_path: Path) -> None:
    _write(root, {".untaped/lint.yml": PY, "rules/no_print.py": NO_PRINT})
    _write(tmp_path, {"other/py.yml": PY, "other/rules/no_print.py": NO_PRINT})
    result = _lint("--with", str(tmp_path / "other" / "py.yml"))
    assert result.exit_code == 1, result.stderr
    assert "linters.py is also declared by" in result.stderr


def test_config_replaces_the_repository_s_file_and_with_still_adds(
    root: Path, tmp_path: Path
) -> None:
    _write(
        root,
        {".untaped/lint.yml": "version: 1\nname: house\nignore: ['acme.no-todo:notes/b.txt']\n"},
    )
    _write(tmp_path, {"shared/team.yml": NAMED, "shared/bare.yml": "version: 1\nname: bare\n"})
    shared = tmp_path / "shared"
    result = _lint("--config", str(shared / "bare.yml"), "--with", str(shared / "team.yml"))
    assert _found(result) == [("acme.no-todo", "notes/a.txt"), ("acme.no-todo", "notes/b.txt")]


# --- a rule module of a lint file that is not the repository's own -------------

_IMPORTS = "from collections.abc import Iterator\n"


def _rule_imports(result: Result) -> list[tuple[str, str, str, int]]:
    """Each ``lint.rule-imports`` finding: its target, and its location's path and line."""
    return [
        (row["rule"], row["target"], row["location"]["path"], row["location"]["line"])
        for row in json.loads(result.stdout or "[]")
    ]


@pytest.mark.parametrize("marker", ["", "  # untaped: allow lint.rule-imports"])
def test_a_rule_module_outside_the_tree_is_named_by_its_absolute_path(
    tmp_path: Path, marker: str
) -> None:
    """Never by its path from its lint file's folder, which names another file here."""
    module = NO_PRINT.replace(_IMPORTS, f"import yaml{marker}\n{_IMPORTS}")
    _write(tmp_path, {"other/py.yml": PY, "other/rules/no_print.py": module})
    result = _lint("--with", str(tmp_path / "other" / "py.yml"))
    path = (tmp_path / "other" / "rules" / "no_print.py").resolve().as_posix()
    assert _rule_imports(result) == ([] if marker else [("lint.rule-imports", path, path, 3)])
    assert ("1 ignored" in result.stderr) == bool(marker)


@pytest.mark.parametrize("marker", ["", "  # untaped: allow lint.rule-imports"])
def test_a_rule_module_of_a_config_file_in_the_tree_is_named_from_the_tree_root(
    root: Path, marker: str
) -> None:
    module = NO_PRINT.replace(_IMPORTS, f"import yaml{marker}\n{_IMPORTS}")
    _write(root, {"shared/py.yml": PY, "shared/rules/no_print.py": module})
    result = _lint("--config", "shared/py.yml")
    path = "shared/rules/no_print.py"
    assert _rule_imports(result) == ([] if marker else [("lint.rule-imports", path, path, 3)])
    assert ("1 ignored" in result.stderr) == bool(marker)


def test_a_run_over_records_names_a_rule_module_from_its_lint_file_s_root(root: Path) -> None:
    """It has no tree to place the module from."""
    module = NO_PRINT.replace(_IMPORTS, f"import yaml\n{_IMPORTS}")
    _write(root, {".untaped/lint.yml": PY, "rules/no_print.py": module})
    result = run(
        ["--stdin", "--select", "lint.rule-imports", "-f", "json"],
        input=pipe(Widget(name="w")),
        providers={"acme": [Acme]},
    )
    path = "rules/no_print.py"
    assert _rule_imports(result) == [("lint.rule-imports", path, path, 3)]


# --- lint rules ---------------------------------------------------------------


def _applies(*args: str) -> dict[str, bool | None]:
    result = run(["rules", *args, "-f", "json"], providers={"acme": [NoteRules], "gizmo": [Gizmo]})
    assert result.exit_code == 0, result.stderr
    return {row["id"]: row["applies"] for row in json.loads(result.stdout)}


def test_lint_rules_says_which_rules_a_run_here_applies(root: Path, tmp_path: Path) -> None:
    applies = _applies()
    assert applies["acme.no-todo"] is False  # no lint file names acme
    assert applies["lint.error-case"] is False  # not a plugin repository
    assert applies["lint.rule-imports"] is False  # no rule module to read
    assert applies["gizmo.default-branch"] is None  # it runs on the records it is given
    _write(tmp_path, {"shared/team.yml": NAMED})
    assert _applies("--with", str(tmp_path / "shared" / "team.yml"))["acme.no-todo"] is True


def test_lint_rules_applies_a_plugin_repository_s_and_a_lint_file_s_rules(root: Path) -> None:
    project = '[project]\nname = "untaped-x"\n[project.entry-points."untaped.plugins"]\nx = "x:X"\n'
    _write(
        root, {"pyproject.toml": project, ".untaped/lint.yml": PY, "rules/no_print.py": NO_PRINT}
    )
    applies = _applies()
    assert applies["lint.error-case"] is True
    assert applies["lint.rule-imports"] is True
    assert applies["py.no-print"] is True


def test_lint_rules_applies_the_unreadable_file_rule_wherever_a_run_reads_files(
    root: Path,
) -> None:
    """It is a plugin's files' rule and the repository's files' too."""
    assert _applies()["lint.unreadable-file"] is False  # no plugin to check, no file read
    _write(root, {".untaped/lint.yml": NAMED})
    assert _applies()["lint.unreadable-file"] is True  # acme's rules read the files
    (root / "notes" / "latin.txt").write_bytes(b"\xff\xfe\n")
    assert ("lint.unreadable-file", "notes/latin.txt") in _found(_lint())


def test_lint_rules_lists_the_rules_where_the_project_file_cannot_be_read(root: Path) -> None:
    """A run fails there (exit 2); whether it is a plugin repository, nobody can say."""
    _write(root, {"pyproject.toml": "[project\n", ".untaped/lint.yml": NAMED})
    result = run(["rules", "-f", "json"], providers={"acme": [NoteRules], "gizmo": [Gizmo]})
    assert result.exit_code == 0, result.stderr
    applies = {row["id"]: row["applies"] for row in json.loads(result.stdout)}
    assert applies["acme.no-todo"] is True
    assert applies["lint.unreadable-file"] is True
    assert applies["lint.error-case"] is None
    assert f"cannot read {root / 'pyproject.toml'}" in result.stderr
    assert "whether a plugin's rules apply here is not known" in result.stderr
    assert _lint().exit_code == 2


@pytest.mark.usefixtures("fresh_composition")
def test_a_lint_file_s_own_rules_do_not_apply_a_plugin_s(root: Path) -> None:
    _write(root, {".untaped/lint.yml": PY, "rules/no_print.py": NO_PRINT})
    with install(LintPlugin, Linttest, Notes).running():
        repo = repo_file.read(root / ".untaped" / "lint.yml")
        rows = listed_rules(Report(), repo=repo, plugin_repository=False, candidates=_candidates())
        report = lint([], repo=repo, tree_root=root, candidates=_candidates())
    applies = {each.id: each.applies for each in rows}
    assert applies["py.no-print"] is True
    assert applies["notes.no-todo"] is False
    assert [each.rule for each in report.findings] == []
    assert report.notes == [NOTE.replace("acme", "notes")]
