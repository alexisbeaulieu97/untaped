"""house.group-help-length: a group's help shows its command list on the first screen.

A group's ``--help`` prints its class docstring above the command list, so
the docstring is the measure: at most 10 lines keeps the list's top by line
14, with room for its first rows on a 24-line terminal. Longer prose moves
to a guide, linked from the docstring with ``Read first:``.
"""

import ast
from collections.abc import Iterator

from untaped_lint.api import FileLocation, Finding, Tree, finding, rule, target_of

SOURCES = ("packages/*/src/**/*.py", "examples/*/src/**/*.py")
BUDGET = 10
_GROUPS = frozenset({"Group", "Plugin"})


@rule(severity="error")
def group_help_length(tree: Tree) -> Iterator[Finding]:
    """A group's or plugin's docstring is at most 10 lines, so its help lists commands first.

    One finding per Group or Plugin class with commands whose docstring is
    longer than ``BUDGET``; one that runs a command (``runs =``) prints that
    command's help, options first, and is not measured.
    """
    for file in tree.files(*SOURCES):
        for node in ast.walk(file.python()):
            if not isinstance(node, ast.ClassDef) or not _lists_commands(node):
                continue
            count = len((ast.get_docstring(node) or "").splitlines())
            if count > BUDGET:
                yield finding(
                    group_help_length,
                    target_of(file),
                    f"{node.name}: its help opens with {count} lines of prose, over "
                    f"{BUDGET}, so the command list leaves the first screen",
                    location=FileLocation(path=file.path, line=node.lineno),
                    hint="keep two or three sentences and a 'Read first:' line naming a "
                    "guide; move the rest into the guide",
                )


def _lists_commands(node: ast.ClassDef) -> bool:
    """A Group or Plugin subclass that assigns ``commands`` and not ``runs``."""
    bases = {
        base.id if isinstance(base, ast.Name) else getattr(base, "attr", "") for base in node.bases
    }
    targets = [
        target
        for statement in node.body
        for target in (
            statement.targets
            if isinstance(statement, ast.Assign)
            else [statement.target]
            if isinstance(statement, ast.AnnAssign)
            else []
        )
    ]
    assigned = {target.id for target in targets if isinstance(target, ast.Name)}
    return bool(bases & _GROUPS) and "commands" in assigned and "runs" not in assigned
