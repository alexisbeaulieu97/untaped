"""The ``git`` plugin class: what the plugin has, each under its own name.

The ``untaped.plugins`` entry point names :class:`Git`, in this leaf module:
the class imports every command, so the rest of the package (``api``, which
other plugins import) imports without them.
"""

from __future__ import annotations

from untaped.sdk import Plugin, StubSkill
from untaped.sdk.health import DoctorCheck
from untaped_git.commands.credential import Credential
from untaped_git.commands.hosts import Hosts
from untaped_git.commands.store import Store
from untaped_git.doctor import earlier_store_check, store_check, version_check
from untaped_git.hosts import GitHost
from untaped_git.repos import RepoSource
from untaped_git.settings import STORE, GitSettings


class Git(Plugin):
    """Credentials for Git hosts, and the repo store other plugins keep repositories in."""

    settings = GitSettings
    commands = (Credential, Hosts, Store)
    offers = (GitHost, RepoSource)
    store = STORE
    version = DoctorCheck(title="git version", run=version_check)
    repo_store = DoctorCheck(title="git store", run=store_check)
    earlier_store = DoctorCheck(title="earlier repo store", run=earlier_store_check)
    skill = StubSkill(
        "untaped's Git plumbing: the credentials and proxy plugins supply for Git "
        "hosts, the credential helper in untaped's worktrees, and the repo store where "
        "plugins keep repositories. Use when a fetch or push in an untaped worktree "
        "fails to authenticate, or the work concerns where untaped keeps "
        "repositories, their disk use, or the Git version untaped needs."
    )


__all__ = ["Git"]
