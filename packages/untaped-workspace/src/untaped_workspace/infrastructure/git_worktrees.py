"""Git worktrees over the repo store: one store repo per repo URL, many worktrees.

Each repo URL maps to a repo of the git plugin's store
(``untaped_git.api.RepoStore``), opened with the plain-clone layout declared
(``plain_clone=True``): workspace's refs are ``refs/remotes/origin/*`` for the
remote's branches, ``refs/tags/*`` for its tags, ``refs/heads/*`` for
workspace branches. Workspaces get ``git
worktree`` checkouts from it, each with its own config (owner, refspec, URL,
credential helper) written by the store. The store locks each repo itself,
per call; failures become :class:`GitError` keeping git's attribution, and a
branch or directory that is already in use becomes a ``conflict``.

The store repo is blobless: a checkout has its tip's blobs, and the history
backfill that follows (``prefetch(history=)``) brings the rest, so ``git
blame`` and ``git log -p`` run offline. The backfill is never a gate: when it
stops, the worktree is still usable, the private file
``untaped-workspace.json`` records a ``partial`` history, and the next
fetch runs it whole again; once ``complete``, a fetch backfills only the
ranges it moved.

The store repo is load-bearing: every worktree references its objects, so
it goes only through :meth:`LocalGitWorktrees.release`, when ``remove`` drops
the last workspace of a URL. The repo store lock is always the inner lock (see
:mod:`untaped_workspace.application.provision`).

A folder whose worktree the store lost (the store repo was deleted by hand,
:meth:`LocalGitWorktrees.orphaned`) is registered again where it is by
``checkout``: only its ``.git`` file is replaced, so whatever was not pushed
is still in its files, as uncommitted changes.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

from pydantic import BaseModel

from untaped.sdk import System, UntapedError, attribution, plural, shown_path, size_text
from untaped.sdk.storage import NO_PROGRESS, ProgressHandle
from untaped_git.api import GitCommandError, GitResult, run_git
from untaped_workspace.domain.models import (
    Checkout,
    LocalBranch,
    RepoRelease,
    StoredRepo,
    StoreUse,
    WorktreeStatus,
)
from untaped_workspace.domain.safety import archive_blockers
from untaped_workspace.errors import GitError, WorkspaceError

if TYPE_CHECKING:
    from untaped_git.api import RefDelta, RepoStore

type History = Literal["partial", "complete"]


class BackfillMark(BaseModel):
    """Workspace's private file in a store repo: how far its history backfill got."""

    history: History = "partial"


#: What the history backfill walks: every commit of the remote's branches and tags.
HISTORY = ("refs/remotes/origin/*", "refs/tags/*")
_STASH_MARKERS = ("refs/stash", "logs/refs/stash", "reftable")
"""Paths under a common git dir whose absence means no stash (reftable: cannot tell)."""
_BRANCH_IN_USE = ("already checked out", "used by worktree")
_BRANCH_IN_USE_HINT = (
    "the branch is checked out in another workspace: archive that workspace or pick another branch"
)
_EXISTS_HINT = "move the existing directory aside, or use another branch name"
_RESTORED = "the repo store had lost it: its folder's files stay, unpushed work is uncommitted now"
"""What a row adds for a worktree registered again where it was (``orphaned``)."""


class LocalGitWorktrees:
    """:class:`GitWorktrees` backed by the repo store (``git.store_dir``).

    ``plugin`` is workspace's own plugin as the run names it
    (``self.ctx.plugin``): the store keeps each plugin's refs apart.
    """

    def __init__(self, *, plugin: object, git: str = "git", timeout: float = 60.0) -> None:
        self._plugin = plugin
        self._git = git
        self._timeout = timeout

    # -- public port -------------------------------------------------------

    def checkout(
        self, url: str, dest: Path, *, branch: str | None, base: str | None, lock: str | None = None
    ) -> Checkout:
        """Add a worktree at ``dest``: on ``branch``, or detached at the base when ``None``.

        With ``lock``, it is added locked, ``lock`` saying why, so ``git worktree prune`` keeps
        its entry while the project is moved or its drive is away. The history
        backfill runs last; when it stops, the checkout still succeeds and
        :attr:`Checkout.backfill_error` says why.

        A ``dest`` that is :meth:`orphaned` is registered again as it is
        (:meth:`_readd`), and the row's detail says so.
        """
        store = self._store(url)
        target = dest.absolute()
        orphan = self.orphaned(url, target)
        delta = store.fetch(branches=["*"], tags=["*"], prune=True)
        history = self._history(store)
        picked = base if base is not None else self._default_branch(store, url)
        refs = self._refs(store, branch, picked)
        start = _base_ref(picked, refs, url)
        self._forget_gone(store, target)
        store.run(["worktree", "prune"])

        def add(ref: str, new_branch: str | None = None) -> None:
            if orphan:
                self._readd(store, target, ref, new_branch, lock=lock)
            else:
                store.worktree_add(target, ref, branch=new_branch, lock_reason=lock)

        if branch is None:
            add(start.ref)
            checkout = Checkout(
                action="checked_out", base=picked, detail=f"read-only at {start.label}"
            )
        else:
            checkout = self._add_writable(store, branch, start, refs, add)
            self._set_upstream(store, branch)
        store.write_worktree_config(target)
        if orphan:
            self._in(target, ["read-tree", "HEAD"])  # the index only: the files stay as they are
            checkout = checkout.model_copy(update={"detail": f"{checkout.detail}; {_RESTORED}"})
        failure = self._backfill(store, delta, history)
        return checkout.model_copy(update={"backfill_error": failure})

    def orphaned(self, url: str, dest: Path) -> bool:
        """Whether ``dest`` is what is left of a worktree ``url``'s store repo no longer has.

        Its ``.git`` file names an entry of that repo that is gone: the repo
        was deleted from the store (and maybe fetched again since), so git
        reads nothing in the folder. A clone of its own, a worktree of
        another repository or of a store elsewhere is not one.
        """
        try:
            text = (dest / ".git").read_text(encoding="utf-8")
        except OSError:  # no folder, or a repository of its own
            return False
        named = text.strip().removeprefix("gitdir:").strip()
        if not named:
            return False
        admin = Path(os.path.realpath(dest / named))
        entries = Path(os.path.realpath(self._store(url).path)) / "worktrees"
        return admin.parent == entries and not admin.exists()

    def status(self, dest: Path, *, branch: str | None, base: str) -> WorktreeStatus | None:
        """Git state of the worktree at ``dest``; ``None`` when it is missing.

        Commits the ``base`` tag reaches are not unpushed work, though no
        branch on origin may have them.
        """
        if not dest.exists():
            return None
        common = self._check_registered(dest)
        out = self._in(dest, ["status", "--porcelain=v2", "--branch"], capture=True).text
        head, upstream, ahead, behind, modified, untracked = _parse_status(out)
        if upstream is not None and not self._has_ref(dest, f"refs/remotes/{upstream}"):
            upstream = None  # configured for the first push, but not on origin yet
        return WorktreeStatus(
            branch=head,
            upstream=upstream,
            ahead=ahead,
            behind=behind,
            modified=modified,
            untracked=untracked,
            stashed=self._stashed(dest, branch, common=common),
            unpushed=self._unpushed(dest, base),
            submodules=(dest / ".gitmodules").exists() and self._has_submodules(dest),
        )

    def fetch(self, url: str, dest: Path, *, progress: ProgressHandle = NO_PROGRESS) -> str | None:
        """Fetch ``url``'s store repo, rewrite ``dest``'s config and backfill what moved.

        A no-op when the store has no repo for ``url``. Returns why the
        history backfill stopped (a warning: the fetch itself succeeded), else
        ``None``.
        """
        store = self._store(url)
        if not store.exists():
            return None
        delta = store.fetch(branches=["*"], tags=["*"], prune=True, progress=progress)
        history = self._history(store)
        if dest.is_dir():
            store.write_worktree_config(dest.absolute())
        return self._backfill(store, delta, history, progress=progress)

    def configure(self, url: str, dest: Path) -> None:
        """Rewrite ``dest``'s worktree config for ``url`` (its remote URL and credentials helper).

        A no-op when the store has no repo for ``url`` or ``dest`` is gone.
        """
        store = self._store(url)
        if store.exists() and dest.is_dir():
            store.write_worktree_config(dest.absolute())

    def in_store(self, url: str) -> bool:
        """Whether the repo store holds ``url``'s repo."""
        return self._store(url).exists()

    def remote_branches(self, url: str) -> list[str]:
        """Branch names of ``url``'s store repo as last fetched, sorted; ``[]`` when not stored."""
        refs = self._store(url).refs()
        return sorted(ref.removeprefix("heads/") for ref in refs if ref.startswith("heads/"))

    def stored_repos(self) -> list[StoredRepo]:
        """Every store repo holding ``untaped-workspace.json``, sorted by :attr:`StoredRepo.ident`.

        Read from disk alone (the repo picker opens on it). A repo whose
        recorded URL keys elsewhere, or that has no host (a local path), is
        left out: picking it would fill another store repo.
        """
        from untaped_git.api import RepoStore, store_key  # noqa: PLC0415

        found: list[StoredRepo] = []
        for store in RepoStore.owned_by(
            self._plugin, error=GitError, map_error=_git_error, plain_clone=True
        ):
            key = store_key(store.url)
            if key[0] != "_unknown" and store.path.parts[-len(key) :] == key:
                found.append(StoredRepo(key=key, origin=store.url))
        return sorted(found, key=lambda repo: repo.ident)

    def remove(self, url: str, dest: Path, *, base: str, force: bool) -> None:
        """Remove the worktree at ``dest`` and prune stale worktree entries.

        Unforced, it refuses when work appeared since the status check (the
        ``base`` tag's commits are not work).
        """
        store = self._store(url)
        if not store.exists():
            if not force:
                raise GitError(
                    f"the repo store has no repo for {url}",
                    category="failed",
                    hint="pass --force to delete the directory",
                )
            _delete_tree(dest)
            return
        if dest.exists():
            if not force:
                self._recheck(store, dest, base)
            self._remove_worktree(store, dest, force=force)
        else:
            self._forget_gone(store, dest.absolute())
        store.run(["worktree", "prune"])

    def store_use(self, url: str, *, bases: Collection[str]) -> StoreUse | None:
        """Local branches and workspace worktrees of ``url``'s store repo; ``None``: not stored.

        Commits the tags among ``bases`` reach are not unpushed work.
        """
        store = self._store(url)
        if not store.exists():
            return None
        listed = store.run(["worktree", "list", "--porcelain"], capture=True).text
        checked_out: set[str] = set()
        owned = sum(
            1
            for path, owner in store.worktree_owners().items()
            if owner == "workspace" and path.is_dir()
        )
        for block in listed.split("\n\n"):
            lines = block.splitlines()
            if not lines or "bare" in lines:
                continue
            checked_out.update(
                line.removeprefix("branch refs/heads/")
                for line in lines
                if line.startswith("branch refs/heads/")
            )
        stashed = self._stash_branches(store)
        names = store.run(
            ["for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/"], capture=True
        ).text.split()
        tags = _base_tags(lambda args: store.run(args, capture=True).text, bases)
        branches = tuple(
            LocalBranch(
                name=name,
                checked_out=name in checked_out,
                unpushed=self._unpushed_on(store, name, tags),
                stashed=name in stashed,
            )
            for name in names
        )
        return StoreUse(branches=branches, worktrees=owned)

    def release(self, url: str, *, branches: Sequence[str]) -> RepoRelease:
        """Release ``url``'s store repo for workspace, deleting the local ``branches`` named.

        The store deletes workspace's refs (``refs/remotes/origin/*``, its
        ``HEAD``, ``refs/tags/*``) and its private file; the repo itself goes
        when nobody else holds anything in it. Nothing changes while a
        workspace worktree is registered (``kept``): checked under the repo
        lock, so one a ``create`` just added survives.
        """
        from untaped_git.api import Released  # noqa: PLC0415

        outcome = self._store(url).release(branches=branches, unless_in_use=True)
        if isinstance(outcome, Released) and outcome.plugins.get("workspace"):
            count = plural(outcome.plugins["workspace"], "workspace worktree")
            return RepoRelease(action="kept", detail=f"used by {count}")
        if isinstance(outcome, Released):
            return RepoRelease(action="released", detail=f"kept: {outcome.kept()}")
        return RepoRelease(
            action="removed",
            detail=f"{size_text(outcome.freed_bytes)} freed",
            freed_bytes=outcome.freed_bytes,
        )

    def drop_worktrees(
        self, url: str, under: Path, *, checked: Mapping[Path, str] | None, force: bool
    ) -> list[Path]:
        """Remove workspace's worktrees of ``url``'s store repo at or under ``under``.

        Read from the repo's entries, so a project folder that was moved away
        or is out of reach still loses its entries. ``checked`` maps the
        worktrees the caller checked to their base: only those go (``None``:
        every one under ``under``, for a project whose folder is not here).
        Unforced, each is checked again right before it goes and work that
        appeared since refuses (:class:`GitError`, ``conflict``), leaving the
        ones not yet removed. Returns the worktrees removed.
        """
        store = self._store(url)
        if not store.exists():
            return []
        found = store.worktrees_under(under)
        bases = None if checked is None else {path.absolute(): b for path, b in checked.items()}
        if bases is not None:
            found = [worktree for worktree in found if worktree.absolute() in bases]
        removed: list[Path] = []
        for worktree in found:
            if not worktree.exists():  # its release was asked for: even a deleted project's goes
                store.run(["worktree", "unlock", str(worktree)], check=False)
                removed.append(worktree)
                continue
            if not force and bases is not None:
                self._recheck(store, worktree, bases[worktree.absolute()])
            # unlocked first: forced remove takes a locked one too, and a refusal relocks it
            self._remove_worktree(store, worktree, force=True)
            removed.append(worktree)
        store.run(["worktree", "prune"])
        return removed

    def repair(self, url: str, worktree: Path) -> bool:
        """Reconnect a worktree a project's move carried to ``worktree``; ``False``: none there."""
        store = self._store(url)
        if not store.exists() or not worktree.is_dir():
            return False
        store.repair_worktree(worktree)
        return True

    def stored_url(self, ident: str) -> str | None:
        """The URL the store repo keyed ``ident`` (``host/owner/name``) was fetched from."""
        for repo in self.stored_repos():
            if repo.ident == ident:
                return repo.origin
        return None

    # -- removal -----------------------------------------------------------

    def _recheck(self, store: RepoStore, dest: Path, base: str) -> None:
        """Refuse (``conflict``) when work appeared in ``dest`` since the caller's status check.

        Run right before ``worktree remove``: changes, stashes on the
        checked-out branch, or unpushed commits block it.
        """
        out = self._in(dest, ["status", "--porcelain=v2", "--branch"], capture=True).text
        head, _, _, _, modified, untracked = _parse_status(out)
        status = WorktreeStatus(
            branch=head,
            upstream=None,
            ahead=0,
            behind=0,
            modified=modified,
            untracked=untracked,
            stashed=self._stashed(dest, head, common=store.path),
            unpushed=self._unpushed(dest, base),
        )
        blockers = archive_blockers(status)
        if blockers:
            raise GitError(
                f"{shown_path(dest)}: {', '.join(blockers)}; nothing removed",
                category="conflict",
                hint="the repo changed since the check; run status, then the command again",
            )

    def _remove_worktree(self, store: RepoStore, dest: Path, *, force: bool) -> None:
        """``git worktree remove``; forced, a worktree git refuses is deleted outright.

        ``--force`` twice also removes a locked worktree or one with
        submodules. Git still refuses a worktree the store repo does not know
        (it was recreated) or cannot read; forced, that directory is deleted
        directly.
        """
        flags = ["--force", "--force"] if force else []
        reason = None if force else _lock_reason(store, dest.absolute())
        if reason is not None:  # workspace locks its worktrees; its own remove lets go of the lock
            store.run(["worktree", "unlock", str(dest.absolute())], check=False)
        try:
            store.run(["worktree", "remove", *flags, str(dest.absolute())])
        except GitError:
            if not force:
                if reason is not None:  # still there: locked again, as it was
                    store.lock_worktree(dest.absolute(), reason=reason)
                raise
            _delete_tree(dest)
            store.run(["worktree", "unlock", str(dest.absolute())], check=False)  # prune drops it

    def _forget_gone(self, store: RepoStore, worktree: Path) -> None:
        """Unlock workspace's entry for a worktree whose folder is gone, so prune drops it.

        For a resume or a ``remove`` of one worktree, only when the folder is
        truly absent: a folder whose parent is gone too may be on a drive
        that is away, and its entry stays. A release unlocks without asking
        (:meth:`drop_worktrees`).
        """
        if worktree.exists() or not worktree.parent.exists():
            return
        store.run(["worktree", "unlock", str(worktree)], check=False)

    def _stash_branches(self, store: RepoStore) -> set[str]:
        """Branches stash entries were made on (``WIP on <b>:``, ``On <b>:``)."""
        exists = store.run(["for-each-ref", "--format=%(refname)", "refs/stash"], capture=True)
        if not exists.text.strip():
            return set()
        args = ["reflog", "show", "--format=%gs", "refs/stash"]
        subjects = store.run(args, capture=True, check=False).text.splitlines()
        branches = set()
        for subject in subjects:
            for prefix in ("WIP on ", "On "):
                if subject.startswith(prefix) and ":" in subject:
                    branches.add(subject.removeprefix(prefix).partition(":")[0])
        return branches

    def _unpushed_on(self, store: RepoStore, branch: str, tags: Sequence[str]) -> int:
        """Commits on ``refs/heads/<branch>`` that are not pushed (see :func:`_count_unpushed`)."""
        args = _count_unpushed(f"refs/heads/{branch}", tags)
        return int(store.run(args, capture=True).text.strip() or 0)

    # -- checkout steps ----------------------------------------------------

    def _default_branch(self, store: RepoStore, url: str) -> str:
        """The default branch: the store's ``origin/HEAD``, else asked, else ``main``."""
        from untaped_git.api import default_branch  # noqa: PLC0415

        args = ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"]
        head = store.run(args, capture=True, check=False).text.strip().removeprefix("origin/")
        if head:
            return head
        try:
            return default_branch(url) or "main"
        except UntapedError:
            return "main"  # the fetch just worked: a missing base names the problem better

    def _worktree_branches(self, store: RepoStore) -> set[str] | None:
        """Branches checked out in registered worktrees; ``None`` when there are none."""
        out = store.run(["worktree", "list", "--porcelain"], capture=True).text
        lines = out.splitlines()
        if sum(1 for line in lines if line.startswith("worktree ")) <= 1:
            return None
        return {line.removeprefix("branch ") for line in lines if line.startswith("branch ")}

    def _refs(self, store: RepoStore, branch: str | None, base: str) -> dict[str, str]:
        """Object ids of whichever of the branch (local and origin) and base refs exist.

        The base is looked up as an origin branch and as a tag.
        """
        names = [f"refs/remotes/origin/{base}", f"refs/tags/{base}"]
        if branch is not None:
            names += [f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"]
        args = ["for-each-ref", "--format=%(refname) %(objectname)", *names]
        out = store.run(args, capture=True).text
        pairs = (line.partition(" ") for line in out.splitlines())
        return {ref: oid for ref, _, oid in pairs if ref in names}

    def _readd(
        self, store: RepoStore, target: Path, ref: str, branch: str | None, *, lock: str | None
    ) -> None:
        """Register ``target``, the folder of a worktree the repo lost, again on ``ref``.

        The worktree is added without a checkout in a scratch folder beside
        ``target``, and its ``.git`` file replaces the folder's dangling
        one; nothing else in ``target`` is touched.
        """
        store.prefetch(trees=[ref])  # as worktree_add does: a diff there then runs offline
        scratch = Path(tempfile.mkdtemp(prefix=".untaped-restore-", dir=target.parent))
        fresh = scratch / target.name
        if branch is not None:
            argv = ["-b", branch, str(fresh), ref]
        elif ref.startswith("refs/heads/"):
            argv = [str(fresh), ref.removeprefix("refs/heads/")]
        else:
            argv = ["--detach", str(fresh), ref]
        try:
            with store.locked():  # one step: no prune between the add and the repair
                # --no-checkout writes no file, so it reads no blob (worktree_add always checks out)
                add = ["worktree", "add", "--quiet", "--no-checkout", *argv]
                store.run(add)  # untaped: allow blob-reader
                os.replace(fresh / ".git", target / ".git")
                store.repair_worktree(target)
                if lock is not None:
                    store.lock_worktree(target, reason=lock)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _add_writable(
        self,
        store: RepoStore,
        branch: str,
        start: _Base,
        refs: dict[str, str],
        add: Callable[..., None],
    ) -> Checkout:
        """Add the worktree on ``branch`` through ``add(ref, new_branch=None)``; see the guide."""
        base = start.name
        local = refs.get(f"refs/heads/{branch}")
        remote = refs.get(f"refs/remotes/origin/{branch}")
        tracking = f"origin/{branch}"
        if local and f"refs/heads/{branch}" in (self._worktree_branches(store) or set()):
            raise GitError(
                f"branch '{branch}' is already checked out in another worktree",
                category="conflict",
                hint=_BRANCH_IN_USE_HINT,
            )
        if local and remote:
            detail = self._reconcile(store, branch, same=local == remote)
            add(f"refs/heads/{branch}")
            return Checkout(action="checked_out", base=base, detail=detail)
        if remote:
            add(f"refs/remotes/{tracking}", branch)
            return Checkout(action="checked_out", base=base, detail=f"tracking {tracking}")
        if local:
            add(f"refs/heads/{branch}")
            return Checkout(action="checked_out", base=base, detail="resumed local branch")
        add(start.ref, branch)
        return Checkout(action="created", base=base, detail=f"from {start.label}")

    def _reconcile(self, store: RepoStore, branch: str, *, same: bool) -> str:
        """Fast-forward a local branch behind its remote; describe how the two relate."""
        tracking = f"origin/{branch}"
        if same:
            return f"tracking {tracking}"
        if self._is_ancestor(store, branch, tracking):
            store.run(["branch", "-f", branch, tracking])
            return f"tracking {tracking}"
        if self._is_ancestor(store, tracking, branch):
            return f"resumed; ahead of {tracking}"
        return f"resumed; diverged from {tracking}"

    def _set_upstream(self, store: RepoStore, branch: str) -> None:
        """``origin/<branch>`` as the upstream, so the first ``git push`` creates it."""
        store.run(["config", f"branch.{branch}.remote", "origin"])
        store.run(["config", f"branch.{branch}.merge", f"refs/heads/{branch}"])

    # -- history backfill --------------------------------------------------

    def _history(self, store: RepoStore) -> History | None:
        """The backfill state in ``untaped-workspace.json``; writes ``partial`` when it is new.

        The file is also how the store's report knows workspace uses the repo.
        ``None``: a file is there that this release can't read (damaged, a
        ``history`` it doesn't know, or a newer untaped's); the backfill
        walks the whole history on every fetch and leaves the file as it is.
        """
        from untaped.sdk.storage import (  # noqa: PLC0415  # the data file loads on first use
            Absent,
            Found,
        )

        match store.read_private(BackfillMark):
            case Found(value=mark):
                return mark.history
            case Absent():
                self._record_history(store, "partial")
                return "partial"
            case _:
                return None

    def _record_history(self, store: RepoStore, history: History) -> None:
        store.write_private(BackfillMark(history=history))

    def _backfill(
        self,
        store: RepoStore,
        delta: RefDelta,
        history: History | None,
        *,
        progress: ProgressHandle = NO_PROGRESS,
    ) -> str | None:
        """Bring the blobs of the history the refs reach; why it stopped, else ``None``.

        A ``partial`` history walks every ref whole (an interrupted backfill
        resumes where its packs left off); a ``complete`` one walks only what
        this fetch moved (``<old>..<new>``) or added, so a fetch that brought
        nothing walks nothing. An unknown one (``None``) walks whole and
        records nothing.
        """
        if history == "complete":
            revisions = [f"{move.old}..{move.new}" for move in delta.moved.values()]
            revisions += delta.added.values()
            if not revisions:
                return None
        else:
            revisions = list(HISTORY)
        try:
            store.prefetch(history=revisions, progress=progress)
        except UntapedError as exc:
            if history == "complete":
                self._record_history(store, "partial")
            return str(exc)
        if history == "partial":
            self._record_history(store, "complete")
        return None

    # -- status helpers ----------------------------------------------------

    def _stashed(self, wt: Path, branch: str | None, *, common: Path) -> int:
        """Stash entries made on ``branch``; no git run when ``common`` has no stash."""
        if not any((common / marker).exists() for marker in _STASH_MARKERS):
            return 0
        label = branch if branch is not None else "(no branch)"
        out = self._in(wt, ["stash", "list", "--format=%gs"], capture=True).text
        prefixes = (f"WIP on {label}:", f"On {label}:")
        return sum(1 for line in out.splitlines() if line.startswith(prefixes))

    def _unpushed(self, wt: Path, base: str) -> int:
        """Commits on ``HEAD`` that are not pushed (see :func:`_count_unpushed`)."""
        tags = _base_tags(lambda args: self._in(wt, args, capture=True).text, [base])
        args = _count_unpushed("HEAD", tags)
        out = self._in(wt, args, capture=True).text
        return int(out.strip() or 0)

    def _has_submodules(self, wt: Path) -> bool:
        """Whether any submodule is initialised (``-`` marks an uninitialised one)."""
        out = self._in(wt, ["submodule", "status", "--recursive"], capture=True).text
        return any(line and not line.startswith("-") for line in out.splitlines())

    def _check_registered(self, dest: Path) -> Path:
        """Raise unless ``dest`` is the worktree its git admin directory points back to.

        Returns the worktree's common git directory (its store repo).

        A recreated store repo can leave an old worktree pointing at an admin
        directory that now belongs to another worktree with the same name;
        reading it would report that other worktree's state.
        """
        out = self._in(dest, ["rev-parse", "--absolute-git-dir"], capture=True).text
        admin = Path(out.strip())
        try:
            back = (admin / (admin / "gitdir").read_text().strip()).resolve()
        except OSError:
            back = None
        if back != (dest / ".git").resolve():
            raise GitError(
                f"{shown_path(dest)} is not registered as a worktree of its repo",
                category="failed",
                hint=(
                    "if the workspace directory moved, run git worktree repair in the repo; "
                    "otherwise archive with --force after checking it"
                ),
            )
        try:
            return (admin / (admin / "commondir").read_text().strip()).resolve()
        except OSError:
            return admin

    # -- plumbing ----------------------------------------------------------

    def _store(self, url: str) -> RepoStore:
        from untaped_git.api import RepoStore  # noqa: PLC0415  # keeps CLI startup free of git

        return RepoStore.for_url(
            url, plugin=self._plugin, error=GitError, map_error=_git_error, plain_clone=True
        )

    def _in(
        self, worktree: Path, args: Sequence[str], *, capture: bool = False, check: bool = True
    ) -> GitResult:
        """Run ``git <args>`` in ``worktree`` (no auth: these commands never fetch)."""
        try:
            return run_git(
                args,
                cwd=worktree,
                git=self._git,
                timeout=self._timeout,
                capture=capture,
                check=check,
                ceiling=True,
            )
        except GitCommandError as exc:
            raise _git_error(exc) from exc

    def _has_ref(self, wt: Path, ref: str) -> bool:
        args = ["show-ref", "--verify", "--quiet", ref]
        return self._in(wt, args, check=False).returncode == 0

    def _is_ancestor(self, store: RepoStore, ancestor: str, descendant: str) -> bool:
        args = ["merge-base", "--is-ancestor", ancestor, descendant]
        return store.run(args, check=False).returncode == 0


def _lock_reason(store: RepoStore, worktree: Path) -> str | None:
    """Why the worktree at ``worktree`` is locked (``""`` with no reason); ``None``: not locked."""
    listed = store.run(["worktree", "list", "--porcelain"], capture=True).text
    for block in listed.split("\n\n"):
        lines = block.splitlines()
        if lines and lines[0] == f"worktree {worktree}":
            for line in lines[1:]:
                if line == "locked" or line.startswith("locked "):
                    return line.removeprefix("locked").strip()
    return None


def _delete_tree(path: Path) -> None:
    """Delete ``path`` (gone already is fine); failures are attributed locally."""
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise WorkspaceError(
            f"could not delete {shown_path(path)}: {exc.strerror or exc}",
            category="failed",
            system=System.LOCAL,
            hint="check its permissions and that no process holds it, then retry",
        ) from exc


def _count_unpushed(tip: str, tags: Sequence[str]) -> list[str]:
    """``git rev-list`` counting ``tip``'s commits that no remote-tracking branch nor ``tags`` has.

    The one rule for pushed work, shared by archive's status and remove's
    branch check: a commit any remote has is pushed, not only ``origin``'s.
    """
    return ["rev-list", "--count", tip, "--not", "--remotes", *tags]


def _git_error(exc: GitCommandError) -> GitError:
    """Map a failed git run; a branch or directory already in use is a conflict."""
    stderr = exc.stderr.lower()
    if any(marker in stderr for marker in _BRANCH_IN_USE):
        return GitError(str(exc), category="conflict", hint=_BRANCH_IN_USE_HINT)
    if "already exists" in stderr:
        return GitError(str(exc), category="conflict", hint=_EXISTS_HINT)
    return GitError(str(exc), **attribution(exc))


def _parse_status(out: str) -> tuple[str | None, str | None, int, int, int, int]:
    """Parse ``git status --porcelain=v2 --branch`` output.

    Returns ``(branch, upstream, ahead, behind, modified, untracked)``.
    """
    branch: str | None = None
    upstream: str | None = None
    ahead = 0
    behind = 0
    modified = 0
    untracked = 0
    for line in out.splitlines():
        if line.startswith("# branch.head "):
            head = line[len("# branch.head ") :].strip()
            branch = None if head == "(detached)" else head
        elif line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream ") :].strip() or None
        elif line.startswith("# branch.ab "):
            parts = line[len("# branch.ab ") :].split()
            for p in parts:
                if p.startswith("+"):
                    ahead = int(p[1:])
                elif p.startswith("-"):
                    behind = int(p[1:])
        elif line.startswith("?"):
            untracked += 1
        elif line.startswith(("1 ", "2 ", "u ")):
            modified += 1
    return branch, upstream, ahead, behind, modified, untracked


class _Base(NamedTuple):
    """The base a checkout starts from: its name, its ref and how a row names it."""

    name: str
    ref: str
    label: str


def _base_ref(base: str, refs: dict[str, str], url: str) -> _Base:
    """Origin's branch named ``base``, else the tag; ``not_found`` when neither exists."""
    if f"refs/remotes/origin/{base}" in refs:
        return _Base(base, f"refs/remotes/origin/{base}", f"origin/{base}")
    if f"refs/tags/{base}" in refs:
        return _Base(base, f"refs/tags/{base}", f"tag {base}")
    raise GitError(
        f"base '{base}' is neither a branch nor a tag on origin of {url}", category="not_found"
    )


def _base_tags(git: Callable[[list[str]], str], bases: Collection[str]) -> list[str]:
    """The ``refs/tags/<base>`` refs that exist, read with ``git``; no git run without bases."""
    wanted = [f"refs/tags/{base}" for base in bases if base]
    if not wanted:
        return []
    found = set(git(["for-each-ref", "--format=%(refname)", *wanted]).split())
    return [ref for ref in wanted if ref in found]  # for-each-ref also lists refs under each
