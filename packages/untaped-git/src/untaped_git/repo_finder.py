"""Resolve what the user typed to a :class:`Repo`, asking every plugin that fills ``RepoSource``.

A typed URL becomes a plain repo named by its full path and no provider is
asked. A name is matched (:func:`name_matches`) over every ready
provider's ``repos()`` with the SDK's ``select_one``: a stale listing confirms
a match, never an absence, and two unranked providers listing it are
ambiguous until ``untaped plugin rank`` orders them. Every repo, typed,
listed, picked or piped, passes the provenance check before anything is
fetched.
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence

from untaped.sdk import UsageError, experimental, not_found, q
from untaped.sdk.contracts import (
    Answers,
    NoProviderReady,
    NotFound,
    Ok,
    Skipped,
    gather,
    select_one,
)
from untaped.sdk.storage import NO_PROGRESS, ProgressHandle
from untaped_git.hosts import GitHost
from untaped_git.repos import Repo, RepoSource, looks_like_url, typed_repo
from untaped_git.url import repo_url_parts

_URL_HINT = "pass the repo's clone URL"


@experimental
class RepoFinder:
    """Repos by name over the plugins filling ``RepoSource``, asked once per finder.

    Keep one finder for a command that names several repos: the providers
    are asked the first time a name is resolved, and every later name reads
    the same answers. A caller that takes no clone URL in place of a name
    passes ``offer_url=False``, so its errors' hints don't suggest one.
    """

    def __init__(self, *, offer_url: bool = True) -> None:
        self._offer_url = offer_url
        self._answers: Answers[list[Repo]] | None = None
        self._live: dict[str, Answers[list[Repo]] | None] = {}

    def resolve(self, ident: str, *, progress: ProgressHandle = NO_PROGRESS) -> Repo:
        """The repo ``ident`` names; ``UsageError`` (exit 2) when it is unknown or ambiguous.

        A provider's own failure that could hide the match raises with its
        own category and exit code (an expired token is never "not found").
        ``progress`` counts the providers as they answer, the first time.
        """
        if looks_like_url(ident):
            return self.admit(typed_repo(ident))
        try:
            answers = self._ask(progress)
        except NoProviderReady as exc:
            hint = _unasked_hint(exc, offer_url=self._offer_url)
            raise UsageError(not_found("repo", ident), hint=hint) from None
        try:
            repo = select_one(answers, lambda repo: name_matches(repo.name, ident))
        except NotFound as exc:
            remedy: str | None = exc.hint or (_URL_HINT if self._offer_url else None)
            raise UsageError(_not_found(ident, answers), hint=remedy) from None
        return self.admit(repo)

    def admit(self, repo: Repo) -> Repo:
        """``repo``, unless its source vouches for another host than its URL's (exit 2).

        A source plugin that fills the git plugin's ``GitHost`` for one host
        never issues a URL on another; one that fills no ``GitHost`` (or a
        typed URL, with no source) is not checked.
        """
        source = repo.source
        if source is None:
            return repo
        try:
            homes = gather(GitHost.home, plugins={source.plugin})()
        except NoProviderReady:
            return repo
        host, _ = repo_url_parts(repo.url)
        for answer in homes:
            if isinstance(answer, Ok) and answer.value and answer.value.lower() != host:
                raise UsageError(
                    f"repo {q(repo.name)} from {source.plugin} has a URL on {host or 'no host'}, "
                    f"but {source.plugin} serves {answer.value}: refusing to fetch it",
                    hint=f"pass the clone URL yourself if you trust {repo.url}",
                )
        return repo

    def reask(self, repo: Repo) -> Repo | None:
        """``repo`` as its source plugin lists it now (a live call), admitted.

        ``None`` when nobody can be asked: a typed URL (no source), or a
        source plugin that is uninstalled or not ready in this profile. A
        live call that failed raises its error, even when a stored answer
        stood in: that answer is not "now". A source that no longer lists the
        repo is a ``UsageError`` (exit 2) naming the source.
        """
        source = repo.source
        if source is None:
            return None
        answers = self._reask(source.plugin)
        if answers is None:
            return None
        answers.take_stale()  # a stale answer is refused below with its own error
        for answer in answers:
            if isinstance(answer, Ok) and answer.stale is not None:
                raise answer.stale.error
        try:
            listed = select_one(answers, lambda each: each.name == repo.name)
        except NotFound:
            # The source answered and the repo isn't in it (a changed org, a renamed repo):
            # name who was asked, not "no provider", which reads as nothing installed.
            asked = sorted({answer.plugin for answer in answers if isinstance(answer, Ok)})
            who = ", ".join(asked) or source.plugin
            raise UsageError(f"{who} no longer lists repo {q(repo.name)}") from None
        return self.admit(listed)

    def _reask(self, plugin: str) -> Answers[list[Repo]] | None:
        """``plugin``'s live listing, asked once per finder however many repos it sourced."""
        if plugin not in self._live:
            try:
                self._live[plugin] = gather(RepoSource.repos, refresh=True, plugins={plugin})()
            except NoProviderReady:
                self._live[plugin] = None
        return self._live[plugin]

    def _ask(self, progress: ProgressHandle) -> Answers[list[Repo]]:
        if self._answers is None:
            self._answers = gather(RepoSource.repos, progress=progress)()
        return self._answers


def name_matches(name: str, ident: str) -> bool:
    """Whether the repo ``name`` is what the user typed: ``owner/name`` (any depth) exactly,
    else a bare name against the last segment; case-insensitive."""
    wanted = ident.lower()
    if "/" in ident:
        return name.lower() == wanted
    return name.rpartition("/")[2].lower() == wanted


def _unasked_hint(exc: NoProviderReady, *, offer_url: bool) -> str:
    """``forge wasn't asked: …; set forge.org, or pass the repo's clone URL``."""
    url = f", or {_URL_HINT}" if offer_url else ""
    if not exc.not_ready:
        # Nobody is merely unconfigured: none is installed, or each was set aside.
        return f"{exc}; install or upgrade a plugin that lists repos{url}"
    parts = []
    for plugin, ready in exc.not_ready.items():
        setting = f"; set {ready.spelled}" if ready.spelled else ""
        parts.append(f"{plugin} wasn't asked: {ready.reason}{setting}")
    return f"{'; '.join(parts)}{url}"


def _not_found(ident: str, answers: Answers[list[Repo]]) -> str:
    """``repo not found: 'x'``, naming who wasn't asked and the close matches among every name."""
    message = not_found("repo", ident)
    unasked = [f"{a.plugin} ({a.reason})" for a in answers if isinstance(a, Skipped)]
    if unasked:
        message += f"; not asked: {', '.join(unasked)}"
    names = [repo.name for answer in answers if isinstance(answer, Ok) for repo in answer.value]
    if suggestions := _close(ident, names):
        message += f"; did you mean {', '.join(map(q, suggestions))}?"
    return message


def _close(ident: str, names: Sequence[str]) -> list[str]:
    by_key: dict[str, list[str]] = {}
    for name in names:
        key = name if "/" in ident else name.rpartition("/")[2]
        by_key.setdefault(key.lower(), []).append(name)
    close = difflib.get_close_matches(ident.lower(), list(by_key), n=3)
    return sorted({name for key in close for name in by_key[key]})
