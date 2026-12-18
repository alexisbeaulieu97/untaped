"""Projects: a folder whose ``.untaped/`` holds ``project.json``.

A project is found by walking up from a folder to the nearest
``.untaped/project.json``; ``~`` and ``~/.untaped`` are never one, and a
``.untaped/`` holding only a plugin's committed files (``lint.yml``) is not
one either. ``untaped project init`` makes a folder a project: it writes
``project.json`` (core's data file, :mod:`untaped.sdk.storage.data_file`: its stamp and
``"id": <12 hex digits>``, created exclusively) and a self-ignoring
``.untaped/.gitignore``, and records the project in the home as a reference,
``refs/project-<id>.json`` (:mod:`untaped.sdk.storage._refs`), naming the folder and its
filesystem identity.

"Same folder" is decided by that identity, ``(st_dev, st_ino)``, never by
comparing path strings: a second spelling, a symlink or a bind mount is the
same project; a ``mv`` on one filesystem keeps the identity (a move) and a
copy doesn't. The first use in a process checks the folder against its
reference and only reports; a writing use (the first ``hold()`` or
``release()``, or a mutating ``project`` command) re-checks under the
project's lock and repairs: it records an unrecorded project, follows a move
(asking each hold's owner to repair what points into the folder), or gives a
copy its own id. What it cannot decide (a cross-filesystem move, a copy
while the original's drive is away) it refuses with exit 4, and never
guesses; ``untaped project move OLD NEW`` is the user saying which it was.

A project holds items other plugins own (:mod:`untaped.sdk.storage.holds`):
``project.hold(STORE, item)`` records the hold in its reference, and
``project.release(STORE)`` lets go through the owner.

Each plugin's committed files under ``.untaped/`` are named through
:func:`plugin_committed_path`, so every name there is core's or one plugin's.
"""

from __future__ import annotations

import os
import secrets
import shutil
import threading
from collections.abc import Collection, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator

from untaped.runtime.run_output import Diagnostics
from untaped.sdk._home import CORE, DEFAULT_HOME, PLUGINS_FOLDER, home
from untaped.sdk.errors import ConfigError, ErrorCategory, UsageError
from untaped.sdk.marks import experimental
from untaped.sdk.storage._fs import atomic_write, unlink_lock_file
from untaped.sdk.storage._refs import (
    PROJECT,
    REFS,
    AnchorId,
    Reference,
    RefHolder,
    RefTarget,
    locked,
    read_reference,
    read_references,
    reference_file,
    write_reference,
)
from untaped.sdk.storage.holds import (
    HolderState,
    HolderView,
    HoldOutcome,
    ItemStore,
    UnknownHolder,
    add_hold,
    holder_lock,
    holder_lock_file,
    holds_of,
    release_rows,
    repair_holds,
    view,
)
from untaped.sdk.words import shown_path

if TYPE_CHECKING:
    from untaped.sdk.records import OutcomeRecord

#: The folder a project keeps its untaped files in, at its root.
DIRECTORY = ".untaped"
#: The file that makes a folder a project.
MARKER = "project.json"
#: What ``init`` keeps out of version control: the id and machine records, never config.
#: Each is anchored at ``.untaped/``'s top level and named, so a plugin's committed
#: files (``recipe.lock``, ``lint/``) stay tracked.
GITIGNORE = ("/project.json", f"/{PLUGINS_FOLDER}/")
#: The whole ``.gitignore`` ``init`` creates: those lines and itself.
GITIGNORE_TEXT = "\n".join(("/.gitignore", *GITIGNORE)) + "\n"

_diag = Diagnostics()
_SEEN: dict[str, Project] = {}
_SEEN_GUARD = threading.Lock()


@experimental
class Project(BaseModel):
    """A project: a folder whose ``.untaped/`` holds ``project.json``.

    ``id`` is random at init and stays with the folder through moves;
    ``root`` is the folder, resolved; ``copy_of`` is the original's folder
    while this one is a copy not yet given its own id (its first writing use
    gives it one).
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
    root: Path
    copy_of: Path | None = None

    @property
    def name(self) -> str:
        """The folder's name: how rows name the project (never stored)."""
        return self.root.name

    def locked(self) -> AbstractContextManager[None]:
        """Hold the project's lock for the block: re-entrant; waits 600 s, then exit 5."""
        return holder_lock(holder_of(self), self.name)

    def hold(self, store: ItemStore[Any], item: object) -> None:
        """Hold ``item`` of ``store`` (an item store a composed plugin lists); idempotent.

        A writing use: the project's identity is re-checked under its lock
        first (a copy gets its own id, a move is followed); in a copy, look
        the project up again (``current_project()``) before using it further.
        Hold, then use: call it before the work that needs the item.
        """
        with self.locked():
            here, _ = writing(self)
            add_hold(holder_of(here), store, item)

    def holds[T: str | RootModel[str]](self, store: ItemStore[T]) -> tuple[T, ...]:
        """The items of ``store`` this project holds; only reads."""
        return holds_of(holder_of(self), store)

    def release(
        self,
        store: ItemStore[Any],
        *,
        items: Collection[object] | None = None,
        force: Collection[object] = (),
        dry_run: bool = False,
        leaving: Collection[Project] = (),
    ) -> list[OutcomeRecord]:
        """Let go of this project's holds of ``store`` (or only ``items``) through its owner.

        The service without a prompt, for a plugin's own command that
        previewed and confirmed: one refused or failed plan applies nothing
        and comes back as its row; ``force`` names the items whose refusal
        the user overrides; ``dry_run`` returns the preview and repairs
        nothing. Each row is an ``untaped.hold_outcome`` to emit; a refused
        row's hint is the owner's, and the command adds how to force.
        ``leaving`` are projects the same confirmed command lets go of first
        (``workspace remove`` of several): the preview counts none of them
        as another holder, so it shows what this project's turn will do.
        """
        with self.locked():
            here = self if dry_run else writing(self)[0]
            return release_rows(
                holder_of(here),
                store,
                items=items,
                force=force,
                dry_run=dry_run,
                leaving={holder_of(project) for project in leaving},
            )


def plugin_committed_path(plugin: str, name: str, *, root: Path) -> Path:
    """``<root>/.untaped/<name>``: plugin ``plugin``'s files that people write and may commit.

    ``name`` is the plugin's own: its name (``dotfiles``), ``<plugin>.<ext>``
    (``lint.yml``) or a path under ``<plugin>/`` (``lint/house.py``); any
    other name raises :class:`ValueError`, so a plugin never meets core's
    files or another plugin's. A plugin reaches it as its handle's
    :meth:`~untaped.sdk.PluginHandle.committed`.
    """
    rest = name.removeprefix(f"{plugin}/") if name.startswith(f"{plugin}/") else None
    if rest is not None:
        parts = PurePosixPath(rest).parts
        valid = bool(parts) and not rest.startswith("/") and ".." not in parts
    else:
        extension = name.removeprefix(f"{plugin}.") if name.startswith(f"{plugin}.") else None
        valid = name == plugin or (bool(extension) and "/" not in name)
    if not valid or "\\" in name:
        raise ValueError(
            f"{name!r} is not plugin {plugin}'s to name under {DIRECTORY}/: "
            f"use {plugin!r}, '{plugin}.<ext>' or a path under '{plugin}/'"
        )
    return root / DIRECTORY / name


def holder_of(project: Project) -> RefHolder:
    """``project`` as a holder of references: kind ``project``, its id."""
    return RefHolder(kind=PROJECT, name=project.id)


def untaped_home() -> Path:
    """untaped's home (:func:`untaped.sdk.home`), expanded: never a project."""
    return home().expanduser()


def find_root(start: Path) -> Path | None:
    """The nearest folder from ``start`` up whose ``.untaped/`` holds ``project.json``.

    Reads nothing but the marker's presence: no identity check, no line
    printed. ``~``, ``~/.untaped`` and core's folders in it are skipped.
    """
    start = start.expanduser().resolve()
    for folder in (start, *start.parents):
        if _reserved(folder) is None and (folder / DIRECTORY / MARKER).is_file():
            return folder
    return None


def checkout_root(start: Path) -> Path | None:
    """Return the nearest ancestor of ``start`` holding ``.git``, else ``None``.

    The git checkout a command acts on: where ``skills install --scope local``
    puts skills and where a plugin looks for its repo file. Unlike asking git
    (``git rev-parse --show-toplevel``) it runs nothing (the per-run skills
    check stays cheap) and never fails: outside a checkout, or with no git
    installed, there is no checkout and the caller picks its fallback.
    """
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def nearest_pyproject(start: Path) -> Path | None:
    """The nearest ``pyproject.toml`` from ``start`` up to its checkout or project, if any.

    The walk stops at the farther of the checkout root (:func:`checkout_root`)
    and the project root (the folder holding ``.untaped/project.json``), each
    only when ``start`` is in one, as ``uv`` finds a project from a worktree
    inside it; a stray ``pyproject.toml`` above both is never read. Outside
    both, only ``start`` is looked at.
    """
    start = start.resolve()
    bounds = [root for root in (checkout_root(start), find_root(start)) if root is not None]
    top = min(bounds, key=lambda root: len(root.parts)) if bounds else start
    for folder in (start, *start.parents):
        candidate = folder / "pyproject.toml"
        if candidate.is_file():
            return candidate
        if folder == top:
            break
    return None


def working_directory() -> Path | None:
    """The working directory, or ``None`` when it no longer exists.

    For what goes on without a folder (``project list`` marks no project
    current); a command that needs one lets ``Path.cwd()`` fail, which core
    reports as a usage error (:func:`untaped.runtime.cli_run.report_errors`).
    """
    try:
        return Path.cwd()
    except FileNotFoundError:
        return None


@experimental
def project_at(path: Path) -> Project | None:
    """The project ``path`` is in, or ``None``.

    The first call for a project in a process checks its folder against
    its reference and reports what a writing use would do (a copy, a move,
    a project this home doesn't list); it never writes.
    """
    root = find_root(path)
    return None if root is None else _discover(root)


@experimental
def current_project() -> Project:
    """The project the working directory is in; a usage error (exit 2) outside one."""
    cwd = Path.cwd()
    found = project_at(cwd)
    if found is None:
        raise UsageError(
            f"not in a project: no {DIRECTORY}/{MARKER} in {shown_path(cwd.resolve())} or above",
            hint="make this folder a project with `untaped project init`",
        )
    return found


@experimental
def known_projects() -> tuple[HolderView | UnknownHolder, ...]:
    """Every project this home records, in any state; an unreadable record is an UnknownHolder.

    Only reads: a project that holds nothing is listed too.
    """
    return tuple(view(ref) for ref in project_references())


def project_references() -> list[Reference]:
    """Every ``refs/project-*`` reference, readable or not; no other kind."""
    folder = REFS.place
    return [
        ref
        for ref in read_references()
        if ref.kind == PROJECT
        or (ref.holder is None and ref.file.name.startswith(f"{PROJECT}-"))
        or ref.file == folder  # refs/ can't be listed: any project may be there
    ]


def anchor_state(ref: Reference) -> HolderState:
    """Whether a project reference's folder is ``present``, ``unreadable`` or ``missing``.

    Missing only when the folder (or its id) is gone from a parent that can
    be listed on the recorded device: an ejected drive, an unmounted share
    or another machine's paths read as unreadable, which keeps its holds.
    """
    if ref.anchor is None or ref.anchor_id is None or ref.holder is None:
        return "unreadable"
    try:
        found = _marker_id(ref.anchor)
    except OSError, ValueError:
        return "unreadable"
    if found == ref.holder.name:
        return "present"
    existing = next((p for p in (ref.anchor, *ref.anchor.parents) if os.path.lexists(p)), None)
    if existing is None:
        return "unreadable"
    try:
        device = existing.stat().st_dev
        with os.scandir(existing):
            pass
    except OSError:
        return "unreadable"
    return "missing" if device == ref.anchor_id.dev else "unreadable"


def missing_reason(anchor: Path) -> str:
    """Why a missing project's recorded folder is no longer it: gone, or another's now."""
    if not os.path.lexists(anchor):
        return f"{shown_path(anchor)} is gone"
    try:
        other = _marker_id(anchor) is not None
    except OSError, ValueError:  # a damaged marker is a project's too
        other = True
    return f"{shown_path(anchor)} holds {'another project' if other else 'no project'} now"


# --- init ------------------------------------------------------------------------


type InitAction = Literal["created", "unchanged", "recorded", "repaired", "new id"]


@experimental
@dataclass(frozen=True)
class Initialized:
    """What ``project init`` did to one folder.

    ``picked`` is the run's explicit pick a new project recorded as its
    ``profile:`` (empty when it recorded none). ``kept`` is what the folder
    picks instead, when that differs from the run's explicit pick: a
    ``config.yml`` a new project's folder already held is never replaced,
    and a project that exists keeps its pick, or none (``None`` when nothing
    was kept over the pick).
    """

    project: Project
    action: InitAction
    detail: str
    picked: tuple[str, ...] = ()
    kept: tuple[str, ...] | None = None


@experimental
def init_project(path: Path, *, new_id: bool = False) -> Initialized:
    """Make ``path`` a project, or bring an existing one's record up to date: ``project init``.

    Refuses ``~``, ``~/.untaped`` and core's folders in it, a folder inside
    another project, and a folder holding a recorded one (exit 2). ``new_id`` gives a
    copy its own id; the folder the reference records keeps its id. A new
    project made under an explicit pick (``--profile``, ``UNTAPED_PROFILE``)
    records it as its ``.untaped/config.yml``'s ``profile:``, so the folder
    keeps the environment it was made in; a pick the home doesn't define
    exits 1 before anything is made. A folder that kept a ``config.yml``
    with a ``profile:`` of its own keeps it, and so does a project that
    already exists, whose pick only its file changes
    (:attr:`Initialized.kept`).
    """
    from untaped.runtime.config_file import (  # noqa: PLC0415 - settings load on use
        read_config_dict,
        record_project_pick,
    )
    from untaped.runtime.profile_resolver import (  # noqa: PLC0415
        check_defined,
        explicit_pick,
        named_profiles,
    )

    pick = explicit_pick()
    check_defined(pick, named_profiles(read_config_dict()))
    done = init(path, new_id=new_id)
    if not pick:
        return done
    if done.action != "created":
        from untaped.runtime.folder_layer import (  # noqa: PLC0415 - reads settings
            project_config_path,
            project_picks,
        )

        try:
            held = project_picks(project_config_path(done.project.root))
        except ConfigError:  # doctor reports a file that can't be read
            return done
        return done if held == pick else replace(done, kept=held)
    held = record_project_pick(done.project.root, pick)
    return replace(done, picked=pick) if held == pick else replace(done, kept=held)


def init(path: Path, *, new_id: bool = False) -> Initialized:
    """Make ``path`` a project, or bring an existing one's record up to date; picks aside.

    :func:`init_project` is ``project init``: this, plus recording the run's
    explicit pick on a new project.
    """
    path = path.expanduser().resolve()
    reserved = _reserved(path)
    if reserved is not None:
        raise UsageError(f"{shown_path(path)} cannot be a project: {reserved}")
    if (path / DIRECTORY / MARKER).is_file():
        return _existing(path, new_id=new_id)
    if new_id:
        raise UsageError(
            f"{shown_path(path)} is not a project yet; --new-id is for a copied project",
            hint="run `untaped project init` without --new-id",
        )
    outer = find_root(path)
    if outer is not None:
        raise UsageError(f"{shown_path(outer)} is already a project; projects don't nest")
    inner = _project_below(path)
    if inner is not None:
        raise UsageError(
            f"{shown_path(inner)} is a project inside {shown_path(path)}; projects don't nest"
        )
    project = Project(id=_new_id(), root=path)
    folder = path / DIRECTORY
    # The lock is held before the marker appears, so a racing init or writing
    # use that reads the new id waits until the project is recorded.
    with project.locked():
        REFS.open()  # a home that cannot record it fails here, before the marker is written
        try:
            folder.mkdir(parents=True, exist_ok=True)
            created = _write_marker(folder / MARKER, project.id, exclusive=True)
        except OSError as exc:
            raise ConfigError(
                f"could not make {shown_path(path)} a project: {exc.strerror or exc}"
            ) from exc
        if created:
            _write_gitignore(folder)
            _record(project, path)
    if not created:  # another init won the race: check its project like any other
        return _existing(path, new_id=False)
    _forget(path)
    return Initialized(project, "created", f"{shown_path(path)} is a project (id {project.id})")


def _existing(path: Path, *, new_id: bool) -> Initialized:
    project = _discover(path, report=False)  # init says what it did instead
    if new_id:
        with project.locked():
            situation = _situation(path, project.id)
            if situation.kind in {"ok", "refresh", "moved"}:
                raise UsageError(
                    f"{shown_path(path)} is the folder project {project.name} records; "
                    "--new-id is for a copy of it"
                )
            if situation.kind == "unreadable" or (
                situation.kind == "undecided" and situation.anchor is None
            ):
                # The record can't be read, or this folder can't: it may be the original.
                raise _undecided(project, situation)
            renewed = _renew(path, project.id)
        _forget(path)
        return Initialized(
            renewed, "new id", f"{shown_path(path)} is a project of its own (id {renewed.id})"
        )
    after, before = writing(project)
    was = shown_path(before.anchor or path)
    match before.kind:
        case "unrecorded":
            return Initialized(after, "recorded", f"recorded project {after.name} in this home")
        case "moved":
            return Initialized(
                after, "repaired", f"project {after.name} moved from {was}; its record follows"
            )
        case "copy":
            detail = f"{shown_path(path)} was a copy of {was}; it has its own id ({after.id})"
            return Initialized(after, "new id", detail)
        case _:
            return Initialized(after, "unchanged", f"{shown_path(path)} is already a project")


# --- identity ------------------------------------------------------------------------


type SituationKind = Literal[
    "ok", "refresh", "unrecorded", "unreadable", "copy", "moved", "undecided"
]


@dataclass(frozen=True)
class Situation:
    """How a project's folder stands against its reference.

    ``anchor`` is the folder the reference records; ``reason`` says why an
    ``unreadable`` or ``undecided`` one can't be acted on.
    """

    kind: SituationKind
    reference: Reference | None = None
    anchor: Path | None = None
    reason: str = ""


def writing(project: Project) -> tuple[Project, Situation]:
    """Ready ``project`` for a writing use: re-check under its lock and repair.

    Returns the project now and the situation it acted on, read under the
    lock. Records an unrecorded project, refreshes a changed identity,
    follows a move and gives a copy its own id. Raises :class:`ConfigError`
    (exit 4) when its reference can't be read or it can't tell a move from
    a copy, and (exit 5) when its id changed meanwhile.
    """
    with project.locked():
        try:
            current = _marker_id(project.root)
        except (OSError, ValueError) as exc:
            raise ConfigError(
                f"cannot read {shown_path(project.root)}'s project marker: {exc}"
            ) from exc
        if current is None:
            raise ConfigError(f"{shown_path(project.root)} is no longer a project")
        if current != project.id:
            _forget(project.root)
            raise ConfigError(
                f"{shown_path(project.root)}'s id changed while untaped was checking it",
                hint="run the command again",
                category=ErrorCategory.UNAVAILABLE,
            )
        situation = _situation(project.root, current)
        here = Project(id=current, root=project.root)
        ref = situation.reference
        match situation.kind:
            case "ok" | "refresh" if ref is not None and ref.moved_from:
                _warn_unrepaired(here, follow_move(here, moved_from=None, keep=ref))
            case "ok":
                pass
            case "unrecorded":
                _record(here, project.root)
            case "refresh":
                _record(here, project.root, keep=ref)
            case "moved":
                moved_from = situation.anchor or project.root
                _warn_unrepaired(here, follow_move(here, moved_from=moved_from, keep=ref))
            case "copy":
                here = _renew(project.root, current)
            case _:
                raise _undecided(here, situation)
    _forget(project.root)
    return here, situation


def follow_move(
    project: Project, *, moved_from: Path | None, keep: Reference | None
) -> list[HoldOutcome]:
    """Point ``project``'s reference at its folder now, then ask each owner to repair.

    The reference records each folder it moved from (oldest first) until
    every owner's ``moved`` from it succeeded, so a later writing use
    retries; ``moved_from`` is the folder it just left, if any. A broken
    (quarantined) owner keeps it pending too, while one that isn't installed
    has nothing to run. The rows say what each owner did (``repaired``),
    skipped or failed, one per hold. Runs under the project's lock.
    """
    targets = keep.targets if keep is not None else ()
    # Each folder a repair is still pending from, then the one it just left: what wasn't
    # repaired points into the folder it was in then. Hooks are idempotent.
    earlier = keep.moved_from if keep is not None else ()
    sources = [
        path
        for path in dict.fromkeys((*earlier, *([moved_from] if moved_from is not None else [])))
        if path != project.root and not _same(project.root, path)
    ]
    _record(project, project.root, keep=keep, moved_from=sources)
    rows: dict[RefTarget | None, HoldOutcome] = {}
    pending = []
    for source in sources:
        asked, done = repair_holds(holder_of(project), targets, moved_from=source)
        for key, row in asked.items():  # one row per hold: a failure from any folder wins
            if key not in rows or not rows[key].failed:
                rows[key] = row
        if not done:
            pending.append(source)
    if pending != sources:  # read again: a hold taken meanwhile stays
        keep = read_reference(reference_file(holder_of(project)))
        _record(project, project.root, keep=keep, moved_from=pending)
    return list(rows.values())


def _warn_unrepaired(project: Project, rows: Collection[HoldOutcome]) -> None:
    """A failed repair after a move warns; it never changes an unrelated command's exit code."""
    for row in rows:
        if row.failed:
            _diag.warning(
                f"project {project.name} moved, and {row.plugin} could not repair "
                f"{row.item}: {row.detail}",
                hint="the next command that changes the project tries again",
            )


def recorded_here(root: Path) -> str | None:
    """Why the project at ``root`` is not this home's own yet, or ``None`` when it is.

    Its own: the home records it at this folder (or it moved here, which its
    filesystem identity proves). An unrecorded folder, a copy, or one whose
    record can't be read is not: ``untaped project init`` there is the
    consent step that makes it this home's. Only reads.
    """
    try:
        pid = _marker_id(root)
    except (OSError, ValueError) as exc:
        return f"its project marker can't be read ({exc})"
    if pid is None:
        return "it is no longer a project"
    situation = _situation(root, pid)
    match situation.kind:
        case "ok" | "refresh" | "moved":
            return None
        case "copy":
            return "it is a copy of another project this home records"
        case "unrecorded":
            return "this home doesn't record the project"
        case _:
            return situation.reason or "this home can't tell whether it records the project"


def recording_hint(root: Path) -> str:
    """What makes the project at ``root`` this home's own, when :func:`recorded_here` says why not.

    ``untaped project init`` there, except where that is refused too: a
    folder that moved or was copied, which only its owner can tell apart
    (``project move``, or ``project init --new-id``), and a record that
    can't be read.
    """
    try:
        pid = _marker_id(root)
    except OSError, ValueError:
        pid = None
    if pid is not None:
        situation = _situation(root, pid)
        if situation.kind in ("unreadable", "undecided"):
            hint = _undecided(Project(id=pid, root=root), situation).hint
            if hint is not None:
                return hint
    return f"make the folder this home's project: `untaped project init {root}`"


def _discover(root: Path, *, report: bool = True) -> Project:
    key = str(root)
    with _SEEN_GUARD:
        seen = _SEEN.get(key)
    if seen is not None:
        return seen
    try:
        pid = _marker_id(root)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {shown_path(root)}'s project marker: {exc}") from exc
    if pid is None:  # removed between the walk and now
        raise ConfigError(f"{shown_path(root)} is no longer a project")
    situation = _situation(root, pid)
    project = Project(
        id=pid, root=root, copy_of=situation.anchor if situation.kind == "copy" else None
    )
    if report:
        _report(project, situation)
    with _SEEN_GUARD:
        _SEEN[key] = project
    return project


def _situation(root: Path, pid: str) -> Situation:
    holder = RefHolder(kind=PROJECT, name=pid)
    file = reference_file(holder)
    if not os.path.lexists(file):
        return Situation("unrecorded")
    ref = read_reference(file)
    if ref.opaque is not None or ref.anchor is None or ref.anchor_id is None:
        return Situation("unreadable", ref, reason=f"{shown_path(file)} is {ref.opaque}")
    try:
        here = AnchorId.of(root)
    except OSError as exc:
        # No anchor: this folder itself can't be read, so nothing about it is known.
        return Situation("undecided", ref, None, f"{shown_path(root)} can't be read: {exc}")
    if _same(root, ref.anchor):
        return Situation("ok" if here == ref.anchor_id else "refresh", ref, ref.anchor)
    if here == ref.anchor_id:
        return Situation("moved", ref, ref.anchor)
    state = anchor_state(ref)
    if state == "present":
        try:
            original = AnchorId.of(ref.anchor) == ref.anchor_id
        except OSError:
            original = False
        if original:
            return Situation("copy", ref, ref.anchor)
        reason = f"{shown_path(ref.anchor)} holds its id too, and neither is the folder it recorded"
        return Situation("undecided", ref, ref.anchor, reason)
    reason = f"it recorded {shown_path(ref.anchor)} ({state}), and this folder isn't that one"
    return Situation("undecided", ref, ref.anchor, reason)


def _report(project: Project, situation: Situation) -> None:
    here, name = shown_path(project.root), project.name
    match situation.kind:
        case "unrecorded":
            _diag.info(
                f"project {name} ({here}) isn't recorded in this home; "
                "`untaped project init` there records it"
            )
        case "copy":
            original = situation.anchor or project.root
            _diag.info(
                f"{here} is a copy of project {original.name} ({shown_path(original)}); "
                "`untaped project init` there gives it its own id"
            )
        case "moved":
            was = shown_path(situation.anchor or here)
            _diag.info(
                f"project {name} ({here}) moved from {was}; "
                f"`untaped project move {was} {here}` repairs it",
                unmuted=True,
            )
        case "unreadable" | "undecided":
            error = _undecided(project, situation)
            _diag.warning(str(error), hint=error.hint)
        case _:
            pass


def _undecided(project: Project, situation: Situation) -> ConfigError:
    if situation.kind == "unreadable":
        return ConfigError(
            f"cannot read project {project.name}'s record: {situation.reason}",
            hint="upgrade untaped, or fix or remove that file",
        )
    if situation.anchor is None:  # this folder itself can't be read
        return ConfigError(
            f"cannot tell whether project {project.name} moved or was copied: {situation.reason}",
            hint=f"make {shown_path(project.root)} readable, then run the command again",
        )
    here = shown_path(project.root)
    return ConfigError(
        f"cannot tell whether project {project.name} moved or was copied: {situation.reason}",
        hint=f"if it moved here, `untaped project move {shown_path(situation.anchor)} {here}`; "
        "if this is a copy, `untaped project init --new-id` here gives it its own id",
    )


def _record(
    project: Project,
    root: Path,
    *,
    keep: Reference | None = None,
    moved_from: Sequence[Path] = (),
) -> None:
    """Write the project's reference: this folder, its identity, the targets ``keep`` names.

    ``moved_from`` lists the folders whose repairs haven't all succeeded yet.
    """
    try:
        with locked():
            write_reference(
                holder_of(project),
                keep.targets if keep is not None else (),
                anchor=root,
                anchor_id=AnchorId.of(root),
                moved_from=moved_from,
            )
    except (OSError, ConfigError) as exc:
        # The write's own failure, raised as is or through DataFile; a busy lock says so itself.
        cause = exc if isinstance(exc, OSError) else exc.__cause__
        if not isinstance(cause, OSError) or isinstance(cause, TimeoutError):
            raise
        raise ConfigError(
            f"{shown_path(root)} is a project, but recording it in {shown_path(REFS.place)} "
            f"failed: {cause.strerror or cause}",
            hint="the next command that changes the project records it",
        ) from exc


def _renew(root: Path, old: str) -> Project:
    """Give the copy at ``root`` its own id: a new ``project.json`` and a reference, no holds."""
    project = Project(id=_new_id(), root=root)
    marker = root / DIRECTORY / MARKER
    try:
        current = _marker_id(root)
    except ValueError as exc:
        raise ConfigError(f"cannot read {shown_path(root)}'s project marker: {exc}") from exc
    if current != old:
        raise ConfigError(
            f"{shown_path(root)}'s id changed while untaped was giving it a new one",
            hint="run the command again",
            category=ErrorCategory.UNAVAILABLE,
        )
    _write_marker(marker, project.id)
    with project.locked():
        _record(project, root)
    return project


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


class ProjectMarker(BaseModel):
    """``project.json``: the project's id, on core's data file."""

    id: str

    @field_validator("id")
    @classmethod
    def _an_id(cls, value: str) -> str:
        if not _valid_id(value):
            raise ValueError("is not a project id (12 lowercase hex digits)")
        return value


def _marker_id(root: Path) -> str | None:
    """The id in ``root``'s ``project.json``; ``None`` when there is none.

    Raises :class:`ValueError` for a file that isn't a project marker, that
    can't be read, or that a newer untaped wrote.
    """
    from untaped.sdk.storage.data_file import (  # noqa: PLC0415 - read on first use only
        Absent,
        Found,
        OtherVersion,
        read_data_file,
    )

    marker = root / DIRECTORY / MARKER
    match read_data_file(marker, ProjectMarker):
        case Found(value=found):
            return found.id
        case Absent():
            return None
        case OtherVersion(by=by):
            raise ValueError(f"{shown_path(marker)} was written by a newer untaped ({by})")
        case unreadable:
            raise ValueError(f"{shown_path(marker)} {unreadable.reason}")


def _valid_id(value: str) -> bool:
    return len(value) == 12 and all(char in "0123456789abcdef" for char in value)


def _new_id() -> str:
    return secrets.token_hex(6)


def _write_marker(marker: Path, pid: str, *, exclusive: bool = False) -> bool:
    """Write ``marker`` with ``pid``; with ``exclusive``, only if absent (whether it did)."""
    from untaped.sdk.storage.data_file import (  # noqa: PLC0415 - read on first use only
        write_data_file,
    )

    return write_data_file(marker, ProjectMarker(id=pid), exclusive=exclusive)


def _write_gitignore(folder: Path) -> None:
    """Write ``.gitignore`` ignoring itself and core's machine files, or add those to one."""
    file = folder / ".gitignore"
    try:
        existing = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        atomic_write(file, GITIGNORE_TEXT)
        return
    lines = existing.splitlines()
    missing = [line for line in GITIGNORE if line not in lines]
    if missing:
        separator = "" if not existing or existing.endswith("\n") else "\n"
        atomic_write(file, existing + separator + "\n".join(missing) + "\n")


def _reserved(folder: Path) -> str | None:
    """Why ``folder`` can never be a project, or ``None``.

    The current home and ``~/.untaped`` are both untaped's own. A checkout may
    hold a moved home (``UNTAPED_HOME=<checkout>/.untaped-home``) and stay a
    project; only ``~/.untaped``'s parents are refused for holding it. A
    folder directly in a plugin's own place (``plugins/<plugin>/<place>/NAME``,
    core's aside) may be a project, and nothing deeper: workspace makes each
    workspace a project in its ``checkouts`` place.
    """
    home = Path.home().resolve()
    if folder == home:
        return "it is the home folder"
    default, current = DEFAULT_HOME.expanduser().resolve(), untaped_home().resolve()
    if current.is_relative_to(folder / DIRECTORY):
        return f"its {DIRECTORY} would hold {shown_path(current)}, untaped's own folder"
    for untaped in dict.fromkeys((current, default)):
        if folder == untaped:
            return f"it is {shown_path(untaped)}, untaped's own folder"
        plugins = untaped / PLUGINS_FOLDER
        if folder.is_relative_to(plugins) and (
            len(parts := folder.relative_to(plugins).parts) != 3 or parts[0] == CORE
        ):
            return f"{shown_path(plugins)} is untaped's own"
    if default.is_relative_to(folder):
        return f"it holds {shown_path(default)}, untaped's own folder"
    return None


def _project_below(path: Path) -> Path | None:
    """A recorded project inside ``path``, if any (only recorded ones are seen)."""
    for ref in project_references():
        anchor = ref.anchor
        inside = anchor is not None and anchor != path and anchor.is_relative_to(path)
        if inside and anchor_state(ref) == "present":
            return anchor
    return None


def core_files(root: Path) -> tuple[list[str], list[str]]:
    """What ``remove`` would delete in ``root``'s ``.untaped/``, and what it keeps there."""
    folder = root / DIRECTORY
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return [], []
    deletes, keeps = [], []
    for name in names:
        path = folder / name
        core_file = name in _CORE_FILES or name == ".gitignore"
        if name == PLUGINS_FOLDER and path.is_dir() and not path.is_symlink():
            deletes.append(f"{name}/")
        elif core_file and path.is_file() and (name != ".gitignore" or _untouched(folder)):
            deletes.append(name)
        else:
            keeps.append(name)
    return deletes, keeps


def delete_core_files(root: Path) -> list[str]:
    """Delete core's files in ``root/.untaped``, then empty folders; what stays, by name."""
    folder = root / DIRECTORY
    deletes, _ = core_files(root)
    marker = folder / MARKER
    for name in deletes:
        path = folder / name.rstrip("/")
        if path == marker:
            continue
        if name.endswith("/"):  # core's plugins/ folder, checked a real folder above
            shutil.rmtree(path)
        else:
            with suppress(FileNotFoundError):
                path.unlink()
    with suppress(FileNotFoundError):
        marker.unlink()  # last: until here, the folder is still the project
    with suppress(OSError):
        folder.rmdir()  # only when empty
    with suppress(OSError):
        root.rmdir()
    if not root.exists():
        return []
    return [*core_entries(folder), *(name for name in core_entries(root) if name != DIRECTORY)]


def core_entries(folder: Path) -> list[str]:
    try:
        return sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return []


def _untouched(folder: Path) -> bool:
    try:
        text = (folder / ".gitignore").read_text(encoding="utf-8")
    except OSError:
        return False
    return text == GITIGNORE_TEXT


def holds_left(holder: RefHolder) -> int:
    file = reference_file(holder)
    if not file.exists():
        return 0
    ref = read_reference(file)
    return sum(1 for target in ref.targets if target.item is not None)


#: Core's own files in ``.untaped/`` that removal deletes (``.gitignore`` only when untouched).
_CORE_FILES = (MARKER,)


@experimental
@dataclass(frozen=True)
class ProjectRemoval:
    """What :func:`remove_project` did.

    ``held`` counts the items the project still holds: when it is not zero,
    nothing was removed. Otherwise ``kept`` names what stays in the folder
    (empty when the folder went too).
    """

    held: int = 0
    kept: tuple[str, ...] = ()


@experimental
def remove_project(project: Project) -> ProjectRemoval:
    """Delete what core wrote in ``project`` and forget it, once it holds nothing.

    What ``untaped project remove`` ends with, for a plugin that let go of its
    own holds (``project.release(STORE)``) and made the project itself:
    ``project.json``, ``plugins/`` (every plugin's project files), core's lock
    file and an untouched ``.gitignore`` go, then the home's record;
    ``config.yml`` and people's files stay, and so does the folder unless
    nothing else is in it. While the project still holds items (another
    plugin's, say) nothing is removed and the result says how many. The lock
    file goes once the caller's outermost :meth:`Project.locked` ends.
    """
    with project.locked():
        here = writing(project)[0]
        holder = holder_of(here)
        left = holds_left(holder)
        if left:
            return ProjectRemoval(held=left)
        try:
            kept = delete_core_files(here.root)
            with locked(), suppress(FileNotFoundError):
                reference_file(holder).unlink()
        except OSError as exc:
            raise ConfigError(
                f"could not remove project {here.name}: {exc.strerror or exc}"
            ) from exc
        _forget(here.root)
        unlink_lock_file(holder_lock_file(holder))
    return ProjectRemoval(kept=tuple(kept))


def _forget(root: Path | None = None) -> None:
    """Drop what discovery remembers: for ``root``, or all (``untaped.sdk.testing.plugin``)."""
    with _SEEN_GUARD:
        if root is None:
            _SEEN.clear()
        else:
            _SEEN.pop(str(root), None)


__all__ = [
    "Initialized",
    "Project",
    "ProjectRemoval",
    "checkout_root",
    "current_project",
    "init_project",
    "known_projects",
    "nearest_pyproject",
    "project_at",
    "remove_project",
]
