"""``File.yaml_documents()``: every YAML document of a file, with the line of each key."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest
import yaml

from untaped.sdk.testing import compose_with
from untaped_lint.api import File, YamlDocument
from untaped_lint.testing import run

TEXT = dedent(
    """\
    kind: deployment
    name: deploy
    ---
    kind: runbook
    tasks:
      - name: restart
        shell: systemctl restart app
      - name: ok
        service: {name: app, state: restarted}
    """
)


def _documents(text: str) -> list[YamlDocument]:
    return File(path="a.yml", text=text).yaml_documents()


def test_each_document_has_its_index_its_line_and_its_value() -> None:
    first, second = _documents(TEXT)
    assert (first.index, first.line, first.value) == (
        1,
        1,
        {"kind": "deployment", "name": "deploy"},
    )
    assert (second.index, second.line) == (2, 4)
    assert second.value["tasks"][0] == {"name": "restart", "shell": "systemctl restart app"}


def test_one_document_reads_as_yaml_does() -> None:
    file = File(path="a.yml", text="a: [1, 2]\n")
    [document] = file.yaml_documents()
    assert document.value == file.yaml() == {"a": [1, 2]}


@pytest.mark.parametrize("text", ["", "\n", "# only a comment\n"])
def test_a_file_with_no_document_has_none(text: str) -> None:
    assert _documents(text) == []


def test_an_empty_document_is_counted_so_indexes_match_the_separators() -> None:
    first, empty, third = _documents("a: 1\n---\n---\nb: 2\n")
    assert [first.index, empty.index, third.index] == [1, 2, 3]
    assert empty.value is None
    assert third.line == 4


def test_an_empty_document_is_on_the_line_of_its_separator() -> None:
    """It has no content to start on: not the next document's line, nor one past the file's."""
    documents = _documents("---\n--- # nothing\n# only a comment\n---\na: 1\n---\n")
    assert [each.value for each in documents] == [None, None, {"a": 1}, None]
    assert [each.line for each in documents] == [1, 2, 5, 6]
    assert [each.line_of() for each in documents] == [1, 2, 5, 6]


@pytest.mark.parametrize(
    ("path", "line"),
    [
        (("kind",), 4),
        (("tasks",), 5),
        (("tasks", 0), 6),
        (("tasks", 0, "shell"), 7),
        (("tasks", 1), 8),
        (("tasks", 1, "service", "state"), 9),  # inside a flow mapping
        ((), 4),  # the document itself
    ],
)
def test_line_of_names_the_line_a_key_or_an_item_is_written_on(
    path: tuple[str | int, ...], line: int
) -> None:
    assert _documents(TEXT)[1].line_of(*path) == line


@pytest.mark.parametrize(
    "path",
    [("missing",), ("tasks", 5), ("tasks", "name"), ("kind", "deeper"), ("tasks", 0, "shell", 0)],
)
def test_line_of_a_path_that_names_nothing_is_none(path: tuple[str | int, ...]) -> None:
    assert _documents(TEXT)[1].line_of(*path) is None


def test_a_key_that_is_not_text_is_named_as_it_is_written() -> None:
    [document] = _documents("ports:\n  80: http\n  443: https\n")
    assert document.value == {"ports": {80: "http", 443: "https"}}
    assert document.line_of("ports", 443) == 3
    assert document.line_of("ports", "443") == 3


def test_a_merged_key_is_where_it_is_written_and_an_own_key_wins() -> None:
    [document] = _documents(
        dedent(
            """\
            base: &base
              retries: 3
              timeout: 10
            job:
              <<: *base
              timeout: 60
            """
        )
    )
    assert document.value["job"] == {"retries": 3, "timeout": 60}
    assert document.line_of("job", "retries") == 2  # written in the anchor
    assert document.line_of("job", "timeout") == 6  # the job's own, which wins


def test_an_item_that_is_an_alias_is_where_the_alias_is_written() -> None:
    [document] = _documents(
        dedent(
            """\
            defaults: &defaults
              retries: 3
            name: &name deploy
            tasks:
              - name: one
              - *defaults
              - [*name, *defaults]
              - name: four
            """
        )
    )
    assert document.value["tasks"][1] == {"retries": 3}
    assert [document.line_of("tasks", item) for item in range(4)] == [5, 6, 7, 8]
    assert (document.line_of("tasks", 2, 0), document.line_of("tasks", 2, 1)) == (7, 7)
    assert document.line_of("tasks", 1, "retries") == 2  # under the alias: in its anchor


def test_a_key_written_twice_is_the_one_yaml_keeps() -> None:
    [document] = _documents("a: 1\na: 2\n")
    assert document.value == {"a": 2}
    assert document.line_of("a") == 2


@pytest.mark.parametrize("other", ["\u2028", "\u2029", "\x85"])
def test_a_line_is_the_file_s_line_where_yaml_alone_would_break_one(other: str) -> None:
    """YAML breaks a line at these; an editor, ``file.lines`` and the allow marker don't."""
    file = File(path="a.yml", text=f"a: 'x{other}y'\nb:\n  - c\n---\nd: 1\n")
    first, second = file.yaml_documents()
    assert (first.line_of("b"), first.line_of("b", 0)) == (2, 3)
    assert (second.line, second.line_of("d")) == (5, 5)
    assert file.lines[first.line_of("b", 0) - 1] == "  - c"


def test_documents_compare_by_what_they_hold() -> None:
    assert _documents("a: 1\n") == _documents("a: 1\n")
    assert "node" not in repr(_documents("a: 1\n")[0])


def test_a_document_built_by_hand_knows_only_its_own_line() -> None:
    document = YamlDocument(index=1, line=3, value={"a": 1})
    assert document.line_of() == 3
    assert document.line_of("a") is None


def test_invalid_yaml_is_the_rule_s_raise() -> None:
    with pytest.raises(yaml.YAMLError):
        _documents("a: [1\n")


def test_yaml_on_several_documents_names_yaml_documents() -> None:
    with pytest.raises(yaml.YAMLError, match=r"yaml_documents\(\)"):
        File(path="a.yml", text=TEXT).yaml()


RULE = '''
"""house.no-shell: tasks use a module."""

from collections.abc import Iterator

from untaped_lint.api import FileLocation, Finding, Tree, finding, rule, target_of


@rule(severity="error")
def no_shell(tree: Tree) -> Iterator[Finding]:
    """Tasks use a module, never shell."""
    for file in tree.files("*.yml"):
        for document in file.yaml_documents():
            for number, task in enumerate(document.value.get("tasks", [])):
                if "shell" in task:
                    line = document.line_of("tasks", number, "shell")
                    yield finding(
                        no_shell,
                        target_of(file),
                        "shell task",
                        location=FileLocation(path=file.path, line=line),
                    )
'''


@pytest.mark.usefixtures("fresh_composition")
def test_a_repository_rule_reports_the_line_in_a_file_of_several_documents(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".untaped" / "lint").mkdir(parents=True)
    (tmp_path / ".untaped" / "lint.yml").write_text(
        "version: 1\nname: house\nlinters:\n  house:\n    rules: .untaped/lint\n",
        encoding="utf-8",
    )
    (tmp_path / ".untaped" / "lint" / "no_shell.py").write_text(RULE, encoding="utf-8")
    (tmp_path / "runbook.yml").write_text(TEXT, encoding="utf-8")
    with compose_with("lint"):
        report = run(root=tmp_path)
    assert not report.failures
    assert [
        (each.rule, each.location and each.location.table_text()) for each in report.findings
    ] == [("house.no-shell", "runbook.yml:7")]
