"""Git plugin settings: where the repo store lives, and how worktrees ask for credentials."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from untaped.sdk import key, settings_of
from untaped.sdk.storage import Dir


class GitSettings(BaseModel):
    """User-tunable ``git`` profile settings."""

    model_config = ConfigDict(frozen=True)

    store_dir: Path | None = Field(
        default=None,
        description=(
            "Root of the repo store: one shared bare repository per remote, under "
            "`<store_dir>/<host>/<path>.git`; an absolute path. Unset: `plugins/git/store/` "
            "under the home. A worktree stays with the store it was made in: set this before "
            "the store is used."
        ),
    )
    probe_parallel: int = Field(
        default=8,
        ge=1,
        le=32,
        description=(
            "How many remotes a ref probe reads at once: ls-remote calls, and the "
            "requests a host's own batch probe runs together."
        ),
    )
    untaped_helper_only: bool = Field(
        default=False,
        description=(
            "In untaped's worktrees, ask only untaped for a host's credentials, "
            "instead of your own Git credential helpers first."
        ),
    )


def git_settings() -> GitSettings:
    """The active profile's ``git`` settings.

    The repo store is called from other plugins' code, so it resolves its own
    settings rather than receiving them from a command.
    """
    return settings_of(GitSettings)


#: The repo store's folder: ``git.store_dir``, or ``plugins/git/store/`` under the home.
STORE = Dir(at=key(GitSettings).store_dir)


def store_root() -> Path:
    """The repo store's directory (:data:`STORE`'s path)."""
    return STORE.path


def credential_rank() -> tuple[str, ...]:
    """The plugins ranked for ``GitHost.credential`` (``git.extensions.git_host.rank``)."""
    extensions = getattr(git_settings(), "extensions", None) or {}
    extension = extensions.get("git_host")
    return () if extension is None else tuple(extension.rank.get("credential", ()))
