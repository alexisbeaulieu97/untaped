"""house.group-help-length: a group whose help buries its commands is flagged; others pass."""

from pathlib import Path

from untaped_lint.testing import repo_rule, run_rule, tree

RULE = repo_rule("group-help-length", root=Path(__file__).resolve().parents[2])

LONG = '"""Do things.\n\n' + "More prose.\n" * 10 + '"""'
SHORT = '"""Do things.\n\nWhat a thing is.\n\nRead first: `untaped docs x guides things`.\n"""'


def _module(doc: str, *, base: str = "Group", runs: bool = False) -> str:
    runs_line = "    runs = Run\n" if runs else ""
    return (
        '"""Commands."""\n\nfrom untaped.sdk import Group, Plugin\n\n\n'
        f"class Things({base}):\n    {doc}\n\n    commands = ()\n{runs_line}"
    )


BAD = {
    "packages/untaped-x/src/untaped_x/commands/things.py": _module(LONG),
    "packages/untaped-x/src/untaped_x/plugin.py": _module(LONG, base="Plugin"),
}
GOOD = {
    "packages/untaped-x/src/untaped_x/commands/things.py": _module(SHORT),
    # A group that runs a command shows that command's help: its options come first.
    "packages/untaped-x/src/untaped_x/commands/run.py": _module(LONG, runs=True),
    # Not a group: a command's docstring is its behaviour, however long.
    "packages/untaped-x/src/untaped_x/commands/cmd.py": _module(LONG, base="Command"),
}


def test_group_help_length_flags_the_bad_example() -> None:
    found = run_rule(RULE, tree(BAD))
    assert sorted((each.rule, each.target, each.message) for each in found) == [
        (
            "group-help-length",
            f"packages/untaped-x/src/untaped_x/{name}",
            "Things: its help opens with 12 lines of prose, over 10, so the command "
            "list leaves the first screen",
        )
        for name in ("commands/things.py", "plugin.py")
    ]


def test_group_help_length_passes_the_good_example() -> None:
    assert run_rule(RULE, tree(GOOD)) == []


def test_the_summary_says_the_budget() -> None:
    """The summary is the docstring, which can't interpolate: it states the budget itself."""
    assert str(RULE.__globals__["BUDGET"]) in RULE.summary
