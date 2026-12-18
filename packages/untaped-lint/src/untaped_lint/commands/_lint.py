"""What every lint command shares: the lint files it reads."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field

from untaped.sdk import Command, Document
from untaped_lint.application.repo_file import LintFile
from untaped_lint.config import LintConfig, lint_config
from untaped_lint.settings import LintSettings


class LintCommand(Command[LintSettings]):
    """Base of lint's commands: the lint file found or named by ``--config``, and ``--with``'s."""

    config: Annotated[Path | None, Document(LintFile)] = Field(
        None,
        description="Read this lint file instead of .untaped/lint.yml, and lint the current "
        "directory.",
    )
    with_: Annotated[list[Path], Document(LintFile)] = Field(
        default_factory=list,
        description="Read this lint file too, on top of .untaped/lint.yml or --config's "
        "(repeatable).",
    )

    def lint_config(self, *, tree: bool = True) -> LintConfig:
        """The profile's ``lint.ignore`` and the lint files a run in the working directory reads."""
        return lint_config(Path.cwd(), config=self.config, added=self.with_, tree=tree)
