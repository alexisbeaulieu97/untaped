"""The git plugin's doctor rows: git's version, the store's health, and repos left behind."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from untaped.sdk import plural, shown_path, size_text
from untaped.sdk.health import DoctorResult, PluginContext
from untaped.sdk.network import find_program
from untaped_git.version import below_floor, floor_text, git_version, version_text


def version_check(_ctx: PluginContext) -> DoctorResult:
    """``git.version``: fails below the repo store's floor, warns when git is missing."""
    if find_program("git") is None:
        return DoctorResult(
            ok=True, warn=True, detail="`git` not found on PATH; the repo store will fail"
        )
    version = git_version()
    if version is None:
        return DoctorResult(ok=True, warn=True, detail="could not read `git --version`")
    if below_floor(version):
        return DoctorResult(
            ok=False,
            detail=(
                f"git {version_text(version)} is older than {floor_text()}, which the repo "
                f"store needs; install git {floor_text()} or newer"
            ),
        )
    return DoctorResult(ok=True, detail=f"git {version_text(version)} (floor {floor_text()})")


def store_check(_ctx: PluginContext) -> DoctorResult:
    """``git.repo-store``: warns about paused maintenance and interrupted releases; never fails.

    No fix: nothing untaped runs clears a ``gc.log`` (git retries after a
    day), and an interrupted release finishes on the repo's next use.
    """
    from untaped_git.report import store_report  # noqa: PLC0415
    from untaped_git.settings import store_root  # noqa: PLC0415

    report = store_report(store_root(), version=None)
    problems = []
    if report.gc_log:
        problems.append(
            f"{plural(len(report.gc_log), 'repo')} with gc.log (auto maintenance paused)"
        )
    if report.unowned.repos:
        problems.append(
            f"{plural(report.unowned.repos, 'unowned repo')} "
            "(an interrupted release; finished on next use)"
        )
    if problems:
        return DoctorResult(ok=True, warn=True, detail="; ".join(problems))
    return DoctorResult(
        ok=True,
        detail=f"{plural(report.repos, 'repo')}, {size_text(report.size_bytes)}",
    )


#: How many repos and worktrees a row names before it only counts them.
_NAMED = 3


def earlier_store_check(ctx: PluginContext) -> DoctorResult:
    """``git.earlier-store``: warns while the default place still holds repos, the store elsewhere.

    A worktree stays with the store repo it was made in, and so does what
    projects hold of that repo: after ``git.store_dir`` moves the store, they
    still use the old folder, and commands reading the new one find the repo
    missing. Only the default place (``plugins/git/store/``) is checked: an
    earlier ``git.store_dir`` value is recorded nowhere. Counts only the
    worktrees untaped made (their owner mark) that are still on disk.
    """
    from untaped_git.repo_files import list_repos, worktree_entries  # noqa: PLC0415
    from untaped_git.settings import STORE, store_root  # noqa: PLC0415
    from untaped_git.worktree_config import OWNER_MARK  # noqa: PLC0415

    current, default = store_root(), ctx.plugin.dir / STORE.name
    place = f"the default place, {shown_path(default)}"
    if os.path.realpath(current) == os.path.realpath(default):
        return DoctorResult(ok=True, detail=f"the repo store is in {place}")
    repos = list_repos(default)
    if not repos:
        return DoctorResult(ok=True, detail=f"no repos left in {place}")
    worktrees = [
        entry.path
        for repo in repos
        for entry in worktree_entries(repo)
        if entry.path is not None and entry.path.is_dir() and (entry.admin / OWNER_MARK).is_file()
    ]
    left = f"{plural(len(repos), 'repo')} ({_named([_key(repo, default) for repo in repos])})"
    if worktrees:
        left += f" and {plural(len(worktrees), 'worktree')} ({_named(map(shown_path, worktrees))})"
    return DoctorResult(
        ok=True,
        warn=True,
        detail=(
            f"{shown_path(default)}, the repo store before `git.store_dir` named "
            f"{shown_path(current)}, still holds {left}: those worktrees, and what projects "
            "hold of those repos, use that store, not this one. Unset `git.store_dir` to use "
            "them again, or re-create them in the new store"
        ),
        fix="config unset git.store_dir",
    )


def _key(repo: Path, root: Path) -> str:
    """``host/owner/name``: the repo's place in the store, without ``.git``."""
    return repo.relative_to(root).as_posix().removesuffix(".git")


def _named(items: Iterable[str]) -> str:
    names = list(items)
    shown = ", ".join(names[:_NAMED])
    return shown if len(names) <= _NAMED else f"{shown}, …"
