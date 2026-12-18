"""The ``recipe`` plugin class: what the plugin has, each under its own name.

The ``untaped.plugins`` entry point names :class:`RecipePlugin`, in this leaf
module: the class imports every command.
"""

from __future__ import annotations

from untaped.sdk import Plugin, StubSkill
from untaped.sdk.health import ExecutableCheck
from untaped_recipe.commands.apply import Apply
from untaped_recipe.commands.backups import BackupsGroup
from untaped_recipe.commands.hooks import HooksGroup
from untaped_recipe.commands.library import Edit, Get, Init, List, Validate
from untaped_recipe.commands.packs import PacksGroup
from untaped_recipe.commands.test import Test
from untaped_recipe.settings import LIBRARY, RecipeSettings


class RecipePlugin(Plugin):
    """Apply reusable local recipes to plain directories.

    A recipe is a list of steps (templated files, YAML edits, copies,
    removals) that `apply` runs on each target directory; packs bundle
    recipes with Python hooks (`untaped recipe packs add PATH`). Every change
    is previewed and written only after you confirm, with a backup of each
    file it touches.

    Read first: `untaped docs recipe guides inputs`.
    """

    settings = RecipeSettings
    commands = (Apply, List, Get, Edit, Init, Validate, Test, PacksGroup, HooksGroup, BackupsGroup)
    library = LIBRARY
    uv = ExecutableCheck("uv", purpose="recipe hooks and packs")
    git = ExecutableCheck("git", purpose="installing packs from git")
    skill = StubSkill(
        "Recipe packs and the file changes they apply across many directories or "
        "repos: templated files, YAML edits, copies and removals, with previews, "
        "backups and drift checks, plus authoring and testing packs and hooks. Use "
        "when the work concerns recipes or recipe packs, codemods, the same file "
        "change across many repos, or drift checks."
    )


__all__ = ["RecipePlugin"]
