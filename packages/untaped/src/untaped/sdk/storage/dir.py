"""A place of a plugin's own: ``checkouts = Dir(at=key(WorkspaceSettings).workspaces_dir)``.

A plugin class names the place; core decides where it is and keeps it. By
default it is the folder ``plugins/<plugin>/<attribute>/`` under the home;
``at=`` names a path setting instead (the user's folder, an absolute path),
and an optional one left unset (``Path | None``, ``None``) is the default place.
``file=`` makes the place hold one file of that name. ``layout=N`` numbers
what it holds as a store numbers its layouts (N is the oldest layout this code
still opens), inside the place: ``<place>/<attribute>.v4/``, or
``<place>/index.v4.sqlite3`` with ``file="index.sqlite3"``, so two installs at
different layouts never open each other's data and nothing numbered lands
beside the user's folder (a numbered ``at=`` place keeps its in-use files
there too). References name a numbered place's layout, and ``prune()`` removes
the layouts nothing holds once the plugin has refreshed its own. ``items=``
lets holders (projects) hold things in an unnumbered place (a ``str`` or
``RootModel[str]`` type, with ``release=`` and ``moved=`` as an
:class:`~untaped.sdk.storage.holds.ItemStore` takes them); ``items()`` is that
item store. ``open()`` gives the path, and ``locked(name)`` holds the operation
lock of one thing in the place (``locked()`` the place's own lock), waiting the
declared ``wait=``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import RootModel as PydanticRootModel

from untaped.sdk._block import OwnedBlock
from untaped.sdk._home import CORE, PLUGINS_FOLDER
from untaped.sdk._keys import SettingKey, value_in
from untaped.sdk.errors import ConfigError, ErrorCategory, UntapedError
from untaped.sdk.marks import experimental
from untaped.sdk.storage.lock import operation_lock

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel

    from untaped.sdk.storage.cache import Cache
    from untaped.sdk.storage.holds import ItemStore, LetGo, MoveAsk, Refused, ReleaseAsk
    from untaped.sdk.storage.store import Store

#: ``moved=`` left out: an ``items=`` place must say whether a holder's move needs repair.
_UNSET: object = object()

#: Names core keeps under ``plugins/<plugin>/`` itself: no Dir may take them.
RESERVED = frozenset({"cached", "state", CORE})


@experimental
class Dir(OwnedBlock):
    """A folder of the plugin's own, or one file in it, numbered or not; see the module."""

    block_kind = "dir"

    def __init__(
        self,
        *,
        at: SettingKey | None = None,
        layout: int | None = None,
        file: str | None = None,
        wait: timedelta | None = None,
        items: type[str] | type[PydanticRootModel[str]] | None = None,
        release: Callable[[ReleaseAsk[Any]], LetGo[Any] | Refused] | None = None,
        moved: Callable[[MoveAsk[Any]], str | None] | None | object = _UNSET,
    ) -> None:
        if at is not None and not isinstance(at, SettingKey):
            raise TypeError(f"Dir: at takes a path setting, as in key(Settings).path, not {at!r}")
        if layout is not None and (
            isinstance(layout, bool) or not isinstance(layout, int) or layout < 1
        ):
            raise TypeError(f"Dir: layout takes an integer from 1, not {layout!r}")
        if file is not None and (
            not isinstance(file, str) or not file or Path(file).name != file or file in {".", ".."}
        ):
            raise TypeError(f"Dir: file takes one file name, not {file!r}")
        if wait is not None and (not isinstance(wait, timedelta) or wait < timedelta(0)):
            raise TypeError(f"Dir: wait takes a timedelta of zero or more, not {wait!r}")
        if items is not None and layout is not None:
            raise TypeError(
                "Dir: layout= and items= don't go together: holders hold things by name, "
                "so the things in an items= place are not numbered"
            )
        if items is None and (release is not None or moved is not _UNSET):
            raise TypeError("Dir: release= and moved= go with items=, the type others hold")
        if items is not None and (release is None or moved is _UNSET):
            raise TypeError(
                "Dir: items= needs release= (how a holder lets go) and moved= (a repair, "
                "or None when nothing points into a holder)"
            )
        if items is not None and not (
            items is str or (isinstance(items, type) and issubclass(items, PydanticRootModel))
        ):
            raise TypeError(f"Dir: items takes str or a RootModel[str], not {items!r}")
        if (release is not None and not callable(release)) or not (
            moved is _UNSET or moved is None or callable(moved)
        ):
            raise TypeError("Dir: release= and moved= take functions (moved= may be None)")
        super().__init__()
        self.at = at
        self.layout = layout
        self.file = file
        self.wait = wait
        self.item_type = items
        self.release = release
        self.moved = None if moved is _UNSET else moved
        self._stores: dict[tuple[str, str, Path], Store] = {}
        self._caches: list[Cache[Any]] = []

    def _follow(self, cache: Cache[Any]) -> None:
        """Record that ``cache`` follows this numbered place (``Cache(follows=)``).

        Its folder is per layout and moves with the layouts, as a store's caches do.
        """
        self._caches.append(cache)

    def __repr__(self) -> str:
        options = [
            f"{label}={value!r}"
            for label, value in (("at", self.at), ("layout", self.layout), ("file", self.file))
            if value is not None
        ]
        return f"Dir({', '.join([repr(self.where), *options])})"

    @classmethod
    def name_problem(cls, name: str) -> str | None:
        if name in RESERVED:
            return (
                f"a Dir cannot be named {name!r}: "
                f"core keeps {PLUGINS_FOLDER}/<plugin>/{name} itself"
            )
        return None

    def problems(self) -> tuple[str, ...]:
        if self.layout is None and self.item_type is None:
            return ()
        from untaped.sdk.storage.store import valid_store_name  # noqa: PLC0415 - stores only

        return tuple(
            f"a Dir with layout= or items= is named [a-z][a-z0-9_]*, not {name!r}"
            for name in (self.derived_name(binding.attribute) for binding in self.bindings)
            if not valid_store_name(name)
        )

    @property
    def _label(self) -> str:
        """How a message names the place in a run: ``workspace.checkouts``."""
        return f"{self.plugin}.{self.name}"

    # -- where it is ---------------------------------------------------------

    @property
    def place(self) -> Path:
        """The ``at=`` setting's folder, else ``plugins/<plugin>/<name>`` under the home."""
        from untaped.sdk._run import settings_of  # noqa: PLC0415 - the run imports the SDK

        return self._place_in(
            None if self.at is None else settings_of(SettingKey.model_of(self.at))
        )

    def _place_in(self, settings: BaseModel | None) -> Path:
        """:attr:`place` as ``settings`` (the ``at=`` setting's model) place it."""
        from untaped.sdk._run import (  # noqa: PLC0415 - the run imports the SDK
            current_run,
            setting_name,
        )

        default = current_run().home / PLUGINS_FOLDER / self.plugin / self.name
        if self.at is None or settings is None:
            return default
        value = value_in(self.at, settings)
        if value is None:
            return default  # an optional setting left unset
        folder = Path(value).expanduser() if isinstance(value, str | Path) and value else None
        if folder is None or not folder.is_absolute() or not folder.name:
            setting = setting_name(self.at)
            raise ConfigError(
                f"{self._label}: the setting {setting} holds {str(value)!r}, not an absolute "
                "path to a folder",
            )
        return folder

    @property
    def path(self) -> Path:
        """This code's path: the folder, its file, or this layout's of either. No side effect."""
        if self.layout is None:
            return self.place if self.file is None else self.place / self.file
        return self._store().path()

    def open(self) -> Path:
        """The path, made ready: its folder created; a numbered one held for the process.

        A numbered place is opened as a store opens its layout: its in-use
        lock is held for the rest of the process, so no other install moves
        it while this one reads it.
        """
        path = self._store().open() if self.layout is not None else self.path
        folder = path if self.file is None else path.parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(
                f"{self._label}: cannot create {folder} ({exc.strerror or exc})",
                details={"path": str(folder)},
            ) from exc
        return path

    def prune(self) -> None:
        """Remove this place's other layouts nothing holds, after a complete refresh of it.

        A numbered place only, as a store prunes (:meth:`Store.prune`): only a
        registered install prunes, only after this process opened the place,
        and never a layout a reference names or another process has open.
        Never raises for a numbered place.
        """
        if self.layout is None:
            raise ConfigError(f"{self._label} is not numbered, so it has no other layouts")
        self._store().prune()

    def items(self) -> ItemStore[Any]:
        """The things holders (projects) hold here, as an item store (``items=`` only)."""
        from untaped.sdk.storage.holds import ItemStore  # noqa: PLC0415 - holds imports refs

        if self.item_type is None or self.release is None:
            raise ConfigError(f"{self._label} declares no items=, so nothing in it is held")
        return ItemStore(
            self.plugin,
            self.name,
            item=self.item_type,
            release=self.release,
            moved=cast("Callable[[MoveAsk[Any]], str | None] | None", self.moved),
        )

    def _layouts(self) -> Store:
        """The layouts as composition lists them for references and doctor, read on each use."""
        from untaped.sdk.storage.store import Store  # noqa: PLC0415 - numbered places only

        store = Store(
            self.plugin,
            self.name,
            base=lambda: self.place / (self.file or self.name),
            layout=self.layout or 1,
        )
        for cache in self._caches:
            store._follow(cache)
        return store

    def _store(self) -> Store:
        """The store machinery behind a numbered place, one per plugin, name and folder."""
        from untaped.sdk.storage.store import Store  # noqa: PLC0415 - numbered places only

        base = self.place / (self.file or self.name)
        held = (self.plugin, self.name, base)
        store = self._stores.get(held)
        if store is None:
            store = Store(self.plugin, self.name, base=lambda: base, layout=self.layout or 1)
            for cache in self._caches:
                store._follow(cache)
            self._stores[held] = store
        return store

    # -- its operation locks ---------------------------------------------------

    @contextmanager
    def locked(self, name: str | None = None) -> Iterator[None]:
        """Hold the lock of ``name`` in the place (the place's own lock without one).

        Waits up to the declared ``wait=`` for another process, then fails
        with ``<plugin>.<dir> '<name>' is busy (another untaped process)``,
        hinting to retry once it is done. Taking it again in one thread only
        counts. The place's own lock and its things' locks are separate
        locks, so holding one never waits on the other.
        """
        if self.wait is None:
            raise ConfigError(
                f"{self._label} declares no wait=, which locked() waits: declare one, "
                "or call try_locked()"
            )
        with self._held(name, self.wait.total_seconds()):
            yield

    @contextmanager
    def try_locked(self, name: str | None = None) -> Iterator[bool]:
        """Hold the lock of ``name`` (or the place's own) if no other process does."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self._held(name, 0))
            except UntapedError as exc:
                if exc.category != ErrorCategory.UNAVAILABLE:
                    raise
                held = False
            else:
                held = True
            yield held

    def lock_path(self, name: str | None = None) -> Path:
        """The lock file of ``name`` (or the place's own): under the home, never in the place."""
        from untaped.sdk._run import current_run  # noqa: PLC0415 - the run imports the SDK

        folder = current_run().home / PLUGINS_FOLDER / self.plugin
        if name is None:
            return folder / f"{self.name}.lock"
        digest = hashlib.sha256(name.encode()).hexdigest()[:32]
        return folder / f"{self.name}.locks" / f"{digest}.lock"

    @contextmanager
    def _held(self, name: str | None, timeout: float) -> Iterator[None]:
        if name is not None and (not isinstance(name, str) or not name):
            raise TypeError(f"{self._label}: locked() takes a thing's name, not {name!r}")
        label = self._label + ("" if name is None else f" {name!r}")
        with operation_lock(self.plugin, label, self.lock_path(name), timeout):
            yield
