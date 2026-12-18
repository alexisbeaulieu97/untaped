"""Provision repos into a workspace: resolve, check out in parallel, record the successes.

A repo whose checkout failed leaves no hold behind (its hold is let go
through the owner, workspace's own release plan), and a new workspace whose
every repo failed is removed again, so the corrected ``create`` works as if
the first had never run. A resumed or existing workspace stays as it was.

Lock order: ``create``, ``add``, ``archive`` and ``remove`` take the
project's lock first, then a hold takes workspace's item store lock, then
each repo store call takes that repo's lock inside it. Never take them the
other way: a process holding a repo lock while it waits for a project's lock
can deadlock with one doing the opposite.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from untaped.sdk import Failure, UntapedError, UsageError, bounded_map, q, shown_path
from untaped.sdk.storage import NO_PROGRESS
from untaped_git.api import Repo
from untaped_workspace.application.locate import workspace_root
from untaped_workspace.application.status import resumes
from untaped_workspace.domain.models import (
    Checkout,
    RepoArg,
    RepoSpec,
    WorkspaceRecord,
)
from untaped_workspace.domain.naming import (
    assign_dirs,
    branch_for,
    repo_identity,
    repo_key,
    validate_workspace_name,
)
from untaped_workspace.errors import WorkspaceError
from untaped_workspace.records import RepoOutcome

if TYPE_CHECKING:
    from untaped.sdk.storage import ProgressHandle
    from untaped_workspace.application.ports import (
        GitWorktrees,
        RepoCatalog,
        WorkspaceStore,
    )


@dataclass(frozen=True)
class Provisioned:
    """What ``create`` or ``add`` did: a row per repo, and the workspace's folder.

    ``undone``: the workspace was new and every repo failed, so it was
    removed again (see the module).
    """

    rows: list[RepoOutcome]
    root: Path
    undone: bool = False


@dataclass(frozen=True)
class _Job:
    """One repo to check out."""

    index: int
    arg: RepoArg
    resolved: Repo
    dir: str
    branch: str | None


class ProvisionRepos:
    """The shared flow behind ``workspace create`` and ``workspace add``.

    ``warn`` gets one line per checkout whose history backfill stopped: the
    worktree is there and usable, so it is no failure.
    """

    def __init__(
        self,
        store: WorkspaceStore,
        git: GitWorktrees,
        catalog: RepoCatalog,
        *,
        workspaces_dir: Path,
        branch_template: str,
        parallel: int,
        now: Callable[[], datetime],
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._git = git
        self._catalog = catalog
        self._workspaces_dir = workspaces_dir
        self._branch_template = branch_template
        self._parallel = max(1, parallel)
        self._now = now
        self._warn = warn

    def create(
        self,
        name: str,
        repos: Sequence[RepoArg],
        *,
        on_done: Callable[[RepoOutcome, int, int], None] | None = None,
        progress: ProgressHandle = NO_PROGRESS,
    ) -> Provisioned:
        """Create workspace ``name`` and check out ``repos`` into it (none: an empty workspace).

        A new workspace is the project ``<workspaces_dir>/NAME``, made as
        ``untaped project init`` makes one. An archived workspace of the
        name is resumed where its project is: its repos are checked out
        again, then ``repos``. :func:`create_into` decides which, and what
        is refused.
        ``on_done(row, done, total)`` runs (on the calling thread) as each
        checkout finishes; ``total`` counts the checkouts started (repos
        already present or requested twice are not). ``progress`` counts the
        repo sources asked while names are resolved.
        """
        name = validate_workspace_name(name)
        resolved = self._resolve(repos, progress)
        existing = create_into(self._store, self._workspaces_dir, name)
        new = existing is None
        if existing is None:
            root = workspace_root(self._workspaces_dir, name)
            existing = self._store.start(root, name, at=self._now())
        return self._into(existing, repos, resolved, on_done, new=new)

    def add(
        self,
        record: WorkspaceRecord,
        repos: Sequence[RepoArg],
        *,
        on_done: Callable[[RepoOutcome, int, int], None] | None = None,
        progress: ProgressHandle = NO_PROGRESS,
    ) -> Provisioned:
        """Check out ``repos`` into the workspace ``record`` (an archived one resumes first).

        Any project takes repos: the first ``add`` makes it a workspace. The
        record is read again under the project's lock. ``on_done`` and
        ``progress`` are as for :meth:`create`.
        """
        if not repos and not record.archived:
            from untaped_workspace.commands.create import Add  # noqa: PLC0415 - import cycle

            raise UsageError("no repos given", hint=Add.spelled(record.name, "--repo", "REPO"))
        resolved = self._resolve(repos, progress)
        return self._into(record, repos, resolved, on_done)

    def _into(
        self,
        record: WorkspaceRecord,
        repos: Sequence[RepoArg],
        resolved: Sequence[Repo],
        on_done: Callable[[RepoOutcome, int, int], None] | None,
        *,
        new: bool = False,
    ) -> Provisioned:
        """Under the project's lock: make it a workspace, resume it if archived, check out.

        A ``new`` workspace whose every repo failed is removed again.
        """
        with self._store.locked(record) as current:
            current = self._store.adopt(current, at=self._now())
            if current.archived:  # its recorded repos are checked out again, then the new ones
                recorded = [_again(spec) for spec in current.repos]
                repos = [*recorded, *repos]
                resolved = [*(arg.repo for arg in recorded if arg.repo is not None), *resolved]
                current = self._store.set_archived(current, None)
            current.root.mkdir(parents=True, exist_ok=True)
            rows = self._provision(current, repos, resolved, on_done)
            failed = bool(rows) and all(row.failed for row in rows)
            undone = new and failed and not self._store.remove_project(current).held
            return Provisioned(rows=rows, root=current.root, undone=undone)

    def _resolve(self, repos: Sequence[RepoArg], progress: ProgressHandle) -> list[Repo]:
        """Each argument's repo: the one already chosen (picked, piped), else ``ident`` resolved."""
        return [
            self._catalog.admit(arg.repo)
            if arg.repo is not None
            else self._catalog.resolve(arg.ident, progress=progress)
            for arg in repos
        ]

    def _provision(
        self,
        record: WorkspaceRecord,
        repos: Sequence[RepoArg],
        resolved: Sequence[Repo],
        on_done: Callable[[RepoOutcome, int, int], None] | None,
    ) -> list[RepoOutcome]:
        workspace_dir = record.root
        rows, fresh, again = _partition(record, repos, resolved, workspace_dir, self._git)
        jobs = [*self._jobs(record, fresh), *again]
        specs: dict[int, RepoSpec] = {}
        new = {index for index, _, _ in fresh}
        failed: list[_Job] = []
        finished = 0
        lock = f"untaped project {record.project.id}"
        for job in jobs:  # hold, then use: on this thread, which holds the project's lock
            self._store.hold(record, job.resolved.url)

        def _run(job: _Job) -> Checkout | UntapedError:
            base = job.arg.base or job.resolved.default_branch
            try:
                return self._git.checkout(
                    job.resolved.url,
                    workspace_dir / job.dir,
                    branch=job.branch,
                    base=base,
                    lock=lock,
                )
            except UntapedError as exc:
                return exc

        def _collect(job: _Job, result: Checkout | UntapedError) -> None:
            nonlocal finished
            rows[job.index] = self._row(record.name, workspace_dir, job, result)
            finished += 1
            if on_done is not None:
                on_done(rows[job.index], finished, len(jobs))
            if isinstance(result, Checkout):
                if result.backfill_error is not None and self._warn is not None:
                    self._warn(
                        f"history backfill of {job.resolved.name} stopped: "
                        f"{result.backfill_error}; {resumes(record.name)}"
                    )
                specs[job.index] = RepoSpec(
                    **dict(job.resolved),
                    dir=job.dir,
                    branch=job.branch,
                    base=result.base,
                )
            elif job.index in new:
                failed.append(job)

        try:
            bounded_map(_run, jobs, concurrency=self._parallel, on_each=_collect)
        finally:
            if specs:
                self._store.put_repos(record, [specs[i] for i in sorted(specs)])
        for job in failed:  # a repo the workspace never got keeps no hold
            self._store.let_go(record, job.resolved.url)
        return [rows[i] for i in sorted(rows)]

    def _jobs(
        self, record: WorkspaceRecord, fresh: Sequence[tuple[int, RepoArg, Repo]]
    ) -> list[_Job]:
        """One checkout job per new repo, with its directory and branch."""
        dirs = assign_dirs([repo_identity(repo.url) for _, _, repo in fresh], record.repos)
        return [
            _Job(index, arg, repo, dir_, self._branch(record.name, arg))
            for (index, arg, repo), dir_ in zip(fresh, dirs, strict=True)
        ]

    def _branch(self, workspace: str, arg: RepoArg) -> str | None:
        if arg.read_only:
            return None
        return arg.branch or branch_for(self._branch_template, workspace)

    @staticmethod
    def _row(
        workspace: str, workspace_dir: Path, job: _Job, result: Checkout | UntapedError
    ) -> RepoOutcome:
        common = {
            "workspace": workspace,
            "repo": job.resolved.name,
            "dir": job.dir,
            "branch": job.branch,
            "read_only": job.arg.read_only,
            "target_path": workspace_dir / job.dir,
        }
        if isinstance(result, Checkout):
            return RepoOutcome(
                **common, action=result.action, base=result.base, detail=result.detail
            )
        return RepoOutcome(
            **common,
            action="failed",
            base=job.arg.base or job.resolved.default_branch or "",
            detail=str(result),
            error=Failure.from_exception(result, message=str(result)),
        )


def create_into(store: WorkspaceStore, workspaces_dir: Path, name: str) -> WorkspaceRecord | None:
    """The project ``create NAME`` goes into; ``None`` when it makes a new one.

    The project at ``<workspaces_dir>/NAME`` when there is one (an archived
    workspace to resume, or a plain project). Otherwise the name is looked up
    among the recorded workspaces, as every other command reads it: an
    archived one is resumed wherever its project is now (it was moved, or
    ``workspace.workspaces_dir`` changed since), newest first. An active
    workspace of the name, there or elsewhere, is a conflict, and so is a
    folder :func:`refuse_taken` refuses.
    """
    root = workspace_root(workspaces_dir, name)
    existing = store.at(root)
    if existing is None:
        named = [record for record in store.all() if record.name == name]
        active = [record for record in named if not record.archived]
        existing = active[0] if active else max(named, key=_archived_at, default=None)
    if existing is not None and existing.meta is not None and not existing.archived:
        from untaped_workspace.commands.create import Add  # noqa: PLC0415 - import cycle

        where = "" if existing.root == root else f" at {shown_path(existing.root)}"
        raise WorkspaceError(
            f"workspace {q(name)} already exists{where}",
            category="conflict",
            hint=Add.spelled(name, "--repo", "REPO"),
        )
    if existing is None:
        refuse_taken(store, root, name)
    return existing


def _archived_at(record: WorkspaceRecord) -> datetime:
    assert record.meta is not None and record.meta.archived_at is not None
    return record.meta.archived_at


def _only_settings(path: Path) -> bool:
    """Whether ``path`` holds nothing but a project's settings, ``.untaped/config.yml``.

    What ``remove`` leaves of a workspace ``create`` made under a profile
    pick: the next ``create`` of the name makes the project there again and
    keeps the file, so create, remove, create works.
    """
    folder = path / ".untaped"
    try:
        return (
            [entry.name for entry in path.iterdir()] == [folder.name]
            and not folder.is_symlink()
            and [entry.name for entry in folder.iterdir()] == ["config.yml"]
        )
    except OSError:
        return False


def refuse_taken(store: WorkspaceStore, path: Path, name: str) -> None:
    """Refuse a new workspace ``name`` at ``path``, which is no project now.

    Its folder already holds files (other than the settings file ``remove``
    leaves, :func:`_only_settings`), or the home still records a project
    there whose folder is gone (moved by hand, or deleted): git keeps that
    project's worktrees by path, so a new folder in its place would take
    them over.
    """
    if store.lost(path):
        raise WorkspaceError(
            f"workspace {q(name)} was at {shown_path(path)}, and that folder is gone",
            category="conflict",
            hint=(
                f"if it moved, `untaped project move {shown_path(path)} NEW` says where to; "
                "if it was deleted, `untaped project prune` releases its repos; then the "
                "name is free"
            ),
        )
    if path.is_dir() and any(path.iterdir()) and not _only_settings(path):
        raise WorkspaceError(
            f"workspace directory {shown_path(path)} already exists and is not empty",
            category="conflict",
            hint=(
                "a directory with that name already exists; move it aside or pick another "
                f"name, or make it a project (`untaped project init {shown_path(path)}`) "
                "and add repos to it"
            ),
        )


def _again(spec: RepoSpec) -> RepoArg:
    """A recorded repo, to check out again where it was (a resumed workspace)."""
    repo = Repo.model_construct(**{name: getattr(spec, name) for name in Repo.model_fields})
    return RepoArg(
        ident=spec.name, read_only=spec.read_only, branch=spec.branch, base=spec.base, repo=repo
    )


def _partition(
    record: WorkspaceRecord,
    repos: Sequence[RepoArg],
    resolved: Sequence[Repo],
    workspace_dir: Path,
    git: GitWorktrees,
) -> tuple[dict[int, RepoOutcome], list[tuple[int, RepoArg, Repo]], list[_Job]]:
    """Split requested repos into ``unchanged`` rows, new repos, and recorded ones to check out
    again: their worktree is gone (a resumed workspace, a folder deleted by hand), or the
    repo store lost it and the folder is orphaned (:meth:`GitWorktrees.orphaned`).

    All are keyed by request position; a repo requested twice counts once.
    """
    rows: dict[int, RepoOutcome] = {}
    present = {repo_key(spec.url): spec for spec in record.repos}
    fresh: list[tuple[int, RepoArg, Repo]] = []
    again: list[_Job] = []
    seen: set[tuple[str, ...]] = set()
    for index, (arg, repo) in enumerate(zip(repos, resolved, strict=True)):
        key = repo_key(repo.url)
        if key in seen:
            continue
        seen.add(key)
        spec = present.get(key)
        if spec is None:
            fresh.append((index, arg, repo))
        elif not (workspace_dir / spec.dir).exists() or git.orphaned(
            spec.url, workspace_dir / spec.dir
        ):
            base = arg.base or spec.base
            again.append(
                _Job(index, arg.model_copy(update={"base": base}), repo, spec.dir, spec.branch)
            )
        else:
            rows[index] = RepoOutcome(
                workspace=record.name,
                repo=spec.name,
                dir=spec.dir,
                action="unchanged",
                branch=spec.branch,
                base=spec.base,
                read_only=spec.read_only,
                target_path=workspace_dir / spec.dir,
            )
    return rows, fresh, again
