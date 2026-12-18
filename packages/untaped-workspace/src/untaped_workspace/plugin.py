"""The ``workspace`` plugin class: what the plugin has, each under its own name.

The ``untaped.plugins`` entry point names :class:`WorkspacePlugin`, in this
leaf module, since the class imports every command. The workspace guides
are in :mod:`untaped_workspace.commands._guides`.
"""

from __future__ import annotations

from untaped.sdk import Plugin, StubSkill, experimental
from untaped_workspace.commands.archive import Archive, Remove
from untaped_workspace.commands.create import Add, Create
from untaped_workspace.commands.repos import ReposGroup
from untaped_workspace.commands.run import Run
from untaped_workspace.commands.status import List, Path, Status
from untaped_workspace.infrastructure.project_store import CHECKOUTS, HELD_REPOS, META, WORKTREES
from untaped_workspace.settings import WorkspaceSettings


class WorkspacePlugin(Plugin):
    """Create, archive and remove task workspaces (git worktrees of several repos).

    A workspace is a project folder (`untaped project --help`) holding a git
    worktree of each of its repos, from the git plugin's repo store, on one
    task branch or read-only at a base. Its life: `create` (or `add` in any
    project), work and push, `archive` (the worktrees go, the branches stay),
    then `remove`.

    Read first: `untaped docs workspace guides lifecycle`.
    """

    settings = WorkspaceSettings
    stability = experimental
    commands = (Create, Add, List, Status, Path, Archive, Remove, Run, ReposGroup)
    checkouts = CHECKOUTS
    repos = HELD_REPOS
    worktrees = WORKTREES
    meta = META
    skill = StubSkill(
        "untaped workspaces: one project folder per task holding git worktrees of several "
        "repos on a shared branch. Use when the work concerns an untaped workspace: "
        "making one for a task or ticket, adding repos to one, finding, checking or "
        "cleaning one up. A repo outside a workspace needs only plain git."
    )


__all__ = ["WorkspacePlugin"]
