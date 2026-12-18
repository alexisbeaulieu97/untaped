"""How a profile becomes the one a run reads, said the same wherever a message says it."""

from __future__ import annotations


def ways(name: str) -> str:
    """The three ways profile ``name`` is picked: for a command, a shell or a folder."""
    return (
        f"`--profile {name}` for one command, `export UNTAPED_PROFILE={name}` for a shell, "
        f"`untaped --profile {name} project init` for a folder"
    )
