"""The values plugin as a whole: lint, its plugin check, its surface, the root listing it."""

from __future__ import annotations

import json

from untaped.sdk.testing import assert_surface, check_plugin, invoke_root
from untaped_lint.testing import assert_clean
from untaped_values.plugin import Values


def test_values_passes_lint() -> None:
    assert_clean("values")


def test_values_passes_its_plugin_check() -> None:
    failed = [row for row in check_plugin("values") if row.status in ("fail", "error")]
    assert failed == []


def test_values_keeps_its_surface() -> None:
    assert_surface(Values)  # snapshots/surface.txt beside this file


def test_the_root_lists_the_plugin() -> None:
    listed = invoke_root(["plugin", "list", "--format", "json"])
    assert ("values", "ready") in [(r["name"], r["status"]) for r in json.loads(listed.stdout)]


def test_the_plugin_name_says_it_has_no_commands_and_where_its_pages_are() -> None:
    for argv in (["values", "--help"], ["values"]):
        said = invoke_root(argv)
        assert said.exit_code == 0, said.output
        assert "Usage: untaped values" in said.stdout
        assert "The inputs files declare and commands take through" in said.stdout
        assert "values has no commands" in said.stdout
        assert "untaped docs values" in said.stdout
        assert "One command line for DevOps workflows" not in said.stdout  # not the root's
    listed = invoke_root(["--help"])
    assert "│ values" not in listed.stdout  # nothing to run, so the root lists no entry
