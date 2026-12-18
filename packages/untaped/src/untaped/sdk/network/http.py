"""Thin wrapper around :class:`httpx.Client` with consistent error mapping.

Every HTTP failure (network, timeout, or non-2xx status) is raised as an
:class:`untaped.sdk.errors.HttpError`, so domain layers don't need to know
about httpx-specific exceptions. A request no response came back for says
what its user sees (``cannot reach the github server at <URL>: connection
refused``) and keeps the failure's own text in ``details["cause"]``.

TLS verification is centralised in :func:`resolve_verify`. By default we read
the OS trust store via :mod:`truststore`, which transparently picks up
corporate CAs that have been installed system-wide. Override this with
``untaped.http.ca_bundle_path`` to pin a specific PEM file. Turning checks
off belongs to one server's key (``<plugin>.server.verify_tls``).
"""

from __future__ import annotations

import email.utils
import errno
import hashlib
import logging
import shlex
import socket
import ssl
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC
from functools import cache
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, SecretStr

from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import (
    ACTIVE_PROFILE_ENV,
    DEFAULT_PROFILE,
    fix_option,
    pick_option,
    picked_names,
    selected_profile,
)
from untaped.runtime.redaction import redact_credentials
from untaped.runtime.settings import (
    HttpSettings,
    active_settings_layout,
    load_core_part,
    missing_ca_bundle,
)
from untaped.runtime.settings_env import env_sets_key
from untaped.sdk._run import NoRunError, current_run, run_clock
from untaped.sdk.errors import (
    ConfigError,
    HttpError,
    HttpStatusError,
    HttpTransportError,
    Service,
    UntapedError,
)
from untaped.sdk.health.marks import section_marks
from untaped.sdk.marks import experimental
from untaped.sdk.network.upstream import capped, succeeded
from untaped.sdk.words import command_line, duration_text, q, run_hint

if TYPE_CHECKING:
    import httpx

    from untaped.sdk.network.credentials import Credential, CredentialKey

type AuthFn = Callable[[httpx.Request], httpx.Request]
type Body = Path | Callable[[], Iterable[bytes]]
"""A streamed request's body, readable again for each attempt: a file, or a function
returning its chunks."""
VerifyTypes = bool | str | ssl.SSLContext
PageFetcher = Callable[[str | None], tuple[list[dict[str, Any]], str | None]]

_LOG = logging.getLogger("untaped.http")
_CHUNK = 256 * 1024
#: Where an exchange notes, on its response, how many requests it sent.
_ATTEMPTS = "untaped.attempts"
#: The request arguments that carry a body, which ``body=`` replaces.
_BODY_ARGUMENTS = frozenset({"content", "data", "files", "json"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_REDIRECTS = 20


@dataclass(frozen=True)
class RetryPolicy:
    """How :class:`HttpClient` retries transient HTTP failures.

    Transport failures are retried by *phase*: a pre-send connect failure never
    reached the server and is safe to retry for any method, while a post-send
    read/write error may already have been processed and is retried only for
    ``idempotent_methods``. Retryable statuses (429/503) are likewise retried
    only for ``idempotent_methods`` — a caller whose POST is genuinely
    idempotent (e.g. a search endpoint) opts in by passing a policy whose
    ``idempotent_methods`` includes ``"POST"``. ``Retry-After`` (delta-seconds
    or HTTP-date) is honoured up to ``retry_after_max``; otherwise the delay is
    exponential backoff capped at ``backoff_max``.
    """

    max_attempts: int = 3
    backoff_base: float = 0.5
    backoff_max: float = 30.0
    retry_after_max: float = 60.0
    retry_statuses: tuple[int, ...] = (429, 503)
    honor_retry_after: bool = True
    retry_on_transport: bool = True
    idempotent_methods: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

    def allows_status_retry(self, method: str, status_code: int) -> bool:
        return status_code in self.retry_statuses and method.upper() in self.idempotent_methods

    def allows_transport_retry(self, method: str, *, presend: bool) -> bool:
        return self.retry_on_transport and (presend or method.upper() in self.idempotent_methods)

    def backoff(self, attempt: int) -> float:
        return min(self.backoff_max, self.backoff_base * 2.0 ** (attempt - 1))

    def status_delay(self, attempt: int, retry_after: str | None) -> float:
        if self.honor_retry_after and retry_after:
            parsed = _parse_retry_after(retry_after)
            if parsed is not None:
                return min(parsed, self.retry_after_max)
        return self.backoff(attempt)


class _Inherit:
    """Sentinel: a per-call ``retry`` left unset inherits the client's policy."""


_INHERIT = _Inherit()
_DEFAULT_RETRY = RetryPolicy()
#: The methods that only read, for a request sent at most once (``retry=None``).
_READS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass
class _Sent:
    """One :meth:`HttpClient.request` of a recording client, as it ended.

    The server API block records each request its adapters send, to tell
    whether a write went through before a mismatch (``ServerApi``'s rerun).
    ``idempotent`` is the policy the request was sent with (its ``retry=``,
    else the client's): the rule that decides what may be sent twice. A
    request sent at most once (``retry=None``) reads only as GET, HEAD or
    OPTIONS. ``outcome``: ``answered`` (a response, any status), ``unsent``
    (a transport failure before anything left), ``maybe`` (it may have been
    sent: a transport failure after connecting, or anything else that
    stopped it). ``accepted_nothing`` marks the 404 or 405 a mismatch turned
    into "this server lacks that path or method".
    """

    method: str
    path: str
    idempotent: bool
    outcome: Literal["unsent", "answered", "maybe"] = "unsent"
    status: int | None = None
    accepted_nothing: bool = False

    @property
    def wrote(self) -> bool:
        """Whether this is a write that went through, or may have."""
        if self.idempotent or self.outcome == "unsent":
            return False
        return self.outcome == "maybe" or not self.accepted_nothing

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True)
class _ServerSettings:
    """The settings a client's server was read from, as its failures' hints name them.

    The server API block fills it for the clients it builds; a client built
    from values alone knows neither.
    """

    #: The key holding the server's URL: ``github.server.url``.
    url: str | None = None
    #: The key holding its own certificate check, when it has one: ``github.server.verify_tls``.
    tls: str | None = None


def sent_by(error: BaseException) -> _Sent | None:
    """The recorded request a status error answers (``None``: not a recording client's)."""
    found = getattr(error, "_untaped_sent", None)
    return found if isinstance(found, _Sent) else None


@experimental
@dataclass(frozen=True)
class Downloaded:
    """A file :meth:`HttpClient.download` wrote: where, how many bytes, and their SHA-256.

    First consumer: none in this repository yet; the shape follows what an
    artifact store's client compares against the store's own checksum.
    """

    path: Path
    size: int
    sha256: str


def _parse_retry_after(value: str) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date) to seconds.

    Returns ``None`` when unparseable so the caller falls back to computed
    backoff; a past HTTP-date clamps to ``0`` (retry immediately).
    """
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - run_clock().now()).total_seconds())


def resolve_verify(http: HttpSettings) -> VerifyTypes:
    """Translate :class:`HttpSettings` into a value httpx accepts for ``verify``.

    The absolute path of ``ca_bundle_path`` when one is set (httpx builds a
    default, hostname-checking context from it), else an
    :class:`ssl.SSLContext` on the OS trust store (``truststore``), which makes
    corporate CAs in the OS keychain "just work" without per-user
    configuration.

    A ``ca_bundle_path`` that does not exist raises :class:`ConfigError` naming
    the path (instead of a bare ``FileNotFoundError`` at request time).
    """
    missing = None if http.ca_bundle_path is None else missing_ca_bundle(http.ca_bundle_path)
    if missing is not None:
        raise ConfigError(
            f"{missing} "
            "(fix it with `untaped config set untaped.http.ca_bundle_path <path>` or unset it)"
        )
    context = _ssl_context(http.ca_bundle_path)
    # A pinned CA: hand httpx the path and let it build the (equivalent)
    # default context itself. The bundle was still loaded above so an
    # unreadable/invalid one fails here.
    if http.ca_bundle_path is not None:
        return str(http.ca_bundle_path.expanduser())
    return context


def _ssl_context(ca_bundle_path: Path | None) -> ssl.SSLContext:
    """Build an SSLContext: a bundle-loaded default context, else OS trust.

    An unreadable or unparsable ``ca_bundle_path`` raises :class:`ConfigError`.
    """
    if ca_bundle_path is not None:
        path = ca_bundle_path.expanduser()
        try:
            return ssl.create_default_context(cafile=str(path))
        except (ssl.SSLError, OSError) as exc:
            raise ConfigError(
                f"untaped.http.ca_bundle_path could not be loaded from {path}: {exc} "
                "(fix it with `untaped config set untaped.http.ca_bundle_path <path>` or unset it)"
            ) from exc
    import truststore  # noqa: PLC0415

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class HttpClient:
    """A minimal HTTP client suitable for talking to JSON APIs.

    ``system`` names the service its failures are attributed to (the
    :class:`HttpError` ``system``); :func:`connected_client` passes the
    settings section, and a client without one reports ``http``.
    """

    def __init__(
        self,
        base_url: str = "",
        *,
        timeout: float = 30.0,
        headers: dict[str, str] | None = None,
        auth: AuthFn | None = None,
        verify: VerifyTypes = True,
        proxy: str | None = None,
        retry: RetryPolicy | None = None,
        system: str | None = None,
    ) -> None:
        import httpx  # noqa: PLC0415

        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            headers=headers or {},
            verify=verify,
            proxy=proxy,
        )
        self._auth = auth
        self._retry = retry
        self._timeout = timeout
        self.system = system or HttpError.system
        #: Where each request is recorded as it ends (the server API block's clients only).
        self._record: Callable[[_Sent], None] | None = None
        #: The CA file of the server's key, when the client checks certificates against one.
        self._ca_file: str | None = None
        #: The settings its server was read from, for the hints of a failure to reach it.
        self._settings = _ServerSettings()
        self._proxied = bool(proxy)

    def request(
        self,
        method: str,
        path: str,
        *,
        retry: RetryPolicy | None | _Inherit = _INHERIT,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request, retrying transient failures per the active policy.

        ``retry`` overrides the client's policy for this call: a
        :class:`RetryPolicy` replaces it, ``None`` disables retries, and the
        default (``_INHERIT``) keeps the client's policy. The request is rebuilt
        each attempt so re-signing auth and re-reading the body stay correct.
        Redirects are returned, not followed, unless ``follow_redirects=True``;
        then each hop is signed again and one that leaves the request's origin
        raises :class:`HttpError` naming both, before anything is sent there.
        A final failure carries the client's ``system`` and the number of
        ``attempts`` in its ``details``; a failed status also what was asked
        (``request``: ``GET /repos/acme/site``, the method and the path), for a
        message naming what the server refused. While the upstream budget is capped
        (:mod:`untaped.sdk.network.upstream`), the request is tried once with its timeout
        capped (:func:`~untaped.sdk.network.capped`); a response lifts a ``fail_fast`` cap.
        """
        return self._exchange(method, path, retry=retry, kwargs=kwargs)

    def _exchange(
        self,
        method: str,
        path: str,
        *,
        retry: RetryPolicy | None | _Inherit,
        kwargs: dict[str, Any],
        body: Body | None = None,
        stream: bool = False,
    ) -> httpx.Response:
        """One request to its response, as :meth:`request` documents it.

        With ``stream`` the response comes back with its body unread, for the
        caller to read and close; a failed status still raises, with the
        first bytes of its body. ``body`` is read afresh for every attempt
        and every redirect hop that resends it.
        """
        import httpx  # noqa: PLC0415

        policy = self._retry if isinstance(retry, _Inherit) else retry
        idempotent = _READS if policy is None else policy.idempotent_methods
        record = _Sent(method.upper(), "", idempotent=method.upper() in idempotent)
        if self._record is not None:
            self._record(record)
        follow = bool(kwargs.pop("follow_redirects", False))
        if capped() is not None:
            policy = None
        attempt = 0
        while True:
            attempt += 1
            request = self._client.build_request(method, path, **self._bounded(kwargs))
            if body is not None:
                request = _with_body(request, body)
            record.path = request.url.path
            if self._auth is not None:
                request = self._auth(request)
            started = time.monotonic()
            sent = [request]
            record.outcome = "maybe"  # from here on, it may have left
            try:
                try:
                    response = self._send(
                        sent, follow=follow, started=started, stream=stream, body=body
                    )
                finally:
                    if body is not None:
                        _close_bodies(sent)  # sent or abandoned: nothing reads them again
            except httpx.HTTPError as exc:
                request = sent[-1]
                _log_exchange(request, f"failed: {type(exc).__name__}: {exc}", started)
                # A redirect hop failing to connect still follows a request the
                # server received: retrying resends it, so it is not pre-send.
                presend = len(sent) == 1 and isinstance(
                    exc,
                    httpx.ConnectError
                    | httpx.ConnectTimeout
                    | httpx.PoolTimeout
                    | httpx.ProxyError,
                )
                # Only genuinely transient transport failures are retried; a
                # permanent HTTPError (UnsupportedProtocol, DecodingError,
                # TooManyRedirects, LocalProtocolError) raises immediately
                # rather than burning the backoff budget. So does a certificate
                # that fails its check: trying again cannot make it pass.
                refused = _refused_certificate(exc)
                transient = refused is None and (
                    presend
                    or isinstance(
                        exc,
                        httpx.TimeoutException | httpx.NetworkError | httpx.RemoteProtocolError,
                    )
                )
                if (
                    policy is not None
                    and attempt < policy.max_attempts
                    and transient
                    and policy.allows_transport_retry(method, presend=presend)
                ):
                    _sleep_before_retry(policy.backoff(attempt), attempt, policy)
                    continue
                record.outcome = "unsent" if presend else "maybe"
                raise self._no_response(exc, request, refused, attempt) from exc
            request = sent[-1]
            _log_exchange(request, str(response.status_code), started)
            record.outcome, record.status = "answered", response.status_code
            if response.status_code >= 400:
                if (
                    policy is not None
                    and attempt < policy.max_attempts
                    and policy.allows_status_retry(method, response.status_code)
                ):
                    delay = policy.status_delay(attempt, response.headers.get("Retry-After"))
                    response.close()  # a streamed one is still open
                    _sleep_before_retry(delay, attempt, policy)
                    continue
                error = HttpStatusError(
                    f"HTTP {response.status_code} for {request.url}",
                    status_code=response.status_code,
                    url=str(request.url),
                    body=_streamed_snippet(response, _BODY_LIMIT)
                    if stream
                    else _body_snippet(response, _BODY_LIMIT),
                    system=self.system,
                    details={"attempts": attempt, "request": str(record)},
                )
                error._untaped_sent = record  # type: ignore[attr-defined]
                raise error
            succeeded()
            response.extensions[_ATTEMPTS] = attempt
            return response

    def _no_response(
        self,
        exc: httpx.HTTPError,
        request: httpx.Request,
        refused: ssl.SSLCertVerificationError | None,
        attempt: int,
    ) -> HttpTransportError:
        """The error of a request no response came back for: what a user sees, then what to check.

        A server that could not be reached, did not answer, or showed a
        certificate that fails its check is named with its URL, and the hint
        names the setting to look at. The failure's own text
        (``[Errno 111] Connection refused``) stays in ``details["cause"]``
        and in the ``--verbose`` log. Any other failure keeps its text.
        """
        text = str(exc) or type(exc).__name__
        who = "the server" if self.system == HttpError.system else f"the {self.system} server"
        base = str(self._client.base_url).rstrip("/")
        at = base if base and same_origin(str(request.url), base) else _site(str(request.url))
        if refused is not None:
            message: str | None = _refused_message(refused, who, at)
            hint = _trust_hint(refused, self._ca_file, self._settings.tls)
        else:
            message = _unreached_message(exc, request, f"{who} at {at}")
            hint = None if message is None else self._reach_hint()
        details: dict[str, object] = {"attempts": attempt}
        if message is not None:
            details["cause"] = text
        error = HttpTransportError(
            message or text, url=str(request.url), system=self.system, hint=hint, details=details
        )
        error._untaped_settings = self._settings  # type: ignore[attr-defined]
        return error

    def _reach_hint(self) -> str | None:
        """What to check when the server gave no response: its URL setting, and that it is up."""
        key = self._settings.url
        if key is not None:  # read under this run's pick, so the line shows what the run read
            where = f"check {key} ({run_hint(shlex.join([*pick_option(), 'config', 'get', key]))})"
        elif self.system != HttpError.system:
            where = f"check {self.system}'s URL setting"
        else:
            return None
        proxy = "; its requests go through untaped.http.proxy" if self._proxied else ""
        return f"{where} and that the server is up{proxy}"

    def _send(
        self,
        sent: list[httpx.Request],
        *,
        follow: bool,
        started: float,
        stream: bool = False,
        body: Body | None = None,
    ) -> httpx.Response:
        """Send ``sent[0]``; with ``follow``, its same-origin redirects too.

        Each hop sent is appended to ``sent``, so the caller knows which
        request a failure or the response belongs to. httpx builds each hop
        (``next_request``, its method and body per the status); the hop is
        signed again by the client's ``auth``, and one that resends ``body``
        (a 307 or 308) reads it afresh, since the first send used it up.
        """

        response = self._client.send(sent[0], stream=stream)
        while follow and (hop := response.next_request) is not None:
            response.close()
            request = sent[-1]
            if not same_origin(str(hop.url), str(request.url)):
                raise HttpError(
                    f"refusing to follow a redirect from {_site(str(request.url))} "
                    f"to {_site(str(hop.url))}: it leaves the origin",
                    url=str(request.url),
                    system=self.system,
                    hint=(
                        f"if the server moved to {_site(str(hop.url))} and you trust it, "
                        f"update {self.system}'s URL setting"
                    ),
                )
            if len(sent) > _MAX_REDIRECTS:
                raise HttpError(
                    f"more than {_MAX_REDIRECTS} redirects from {sent[0].url}",
                    url=str(request.url),
                    system=self.system,
                )
            _log_exchange(request, f"{response.status_code} -> {hop.url}", started)
            if body is not None and hop.method == request.method:
                hop = _with_body(hop, body)
            sent.append(hop if self._auth is None else self._auth(hop))
            response = self._client.send(sent[-1], stream=stream)
        return response

    @experimental
    @contextmanager
    def stream(
        self,
        method: str,
        path: str,
        *,
        body: Body | None = None,
        retry: RetryPolicy | None | _Inherit = _INHERIT,
        **kwargs: Any,
    ) -> Iterator[httpx.Response]:
        """Send a request and hand over its response with the body unread.

        ``with client.stream("GET", path) as response:`` then
        ``response.iter_bytes()``, ``iter_lines()`` or ``read()``: the body
        never has to fit in memory. The request is signed, redirected,
        recorded and refused as :meth:`request`'s is, a failed status raises
        with the first bytes of its body, and a failure before the response
        arrives is retried by the same policy. Once the block is reading, a
        broken connection raises :class:`HttpTransportError` and nothing is
        sent again: only the caller knows whether starting over is safe
        (:meth:`download` does, for a file).

        ``body`` is the request's body when it must not be loaded either: a
        file, sent with its length, or a function returning its chunks, sent
        chunked. Each attempt reads it afresh.

        First consumer: :meth:`download` and :meth:`upload`.
        """
        import httpx  # noqa: PLC0415

        if body is not None:
            _only_body(kwargs, "stream(body=...)")
        response = self._exchange(method, path, retry=retry, kwargs=kwargs, body=body, stream=True)
        try:
            yield response
        except httpx.HTTPError as exc:
            _LOG.debug("%s %s broke while its body was read", method, response.request.url)
            raise HttpTransportError(
                str(exc) or type(exc).__name__,
                url=str(response.request.url),
                system=self.system,
                details={"attempts": 1},
            ) from exc
        finally:
            response.close()

    @experimental
    def download(
        self,
        path: str,
        *,
        to: Path,
        retry: RetryPolicy | None | _Inherit = _INHERIT,
        **kwargs: Any,
    ) -> Downloaded:
        """GET ``path`` into the file ``to``, which appears only once it is whole.

        The bytes go to a temporary file beside ``to`` (its folder must
        exist), renamed over it when the transfer ends; a failure leaves
        ``to`` as it was and no temporary file. ``to`` is written as
        :func:`~untaped.sdk.storage.atomic_write` writes: through a symlink,
        an existing file keeping its permission bits. Same-origin redirects
        are followed. Only a ``200`` is the file: any other answer (``204``,
        ``206``, ``304``, a redirect not followed) raises :class:`HttpError`.
        A transfer that breaks midway starts over while the retry policy
        retries a GET's transport failures, every request counted against
        its ``max_attempts`` (``retry=None``: never); a body that cannot be
        decoded is not fetched again. Returns the size and SHA-256 of what
        was written, for the caller to compare with what the server says
        the file is.

        First consumer: none in this repository yet.
        """
        import httpx  # noqa: PLC0415

        from untaped.sdk.storage._fs import staged_write  # noqa: PLC0415 - only a download

        policy = self._retry if isinstance(retry, _Inherit) else retry
        if capped() is not None:
            policy = None
        kwargs.setdefault("follow_redirects", True)
        used = 0  # requests sent so far, every attempt of every start
        while True:
            left = policy and replace(policy, max_attempts=policy.max_attempts - used)
            arrived = False
            digest, size = hashlib.sha256(), 0
            with staged_write(to) as staged:
                try:
                    with self.stream("GET", path, retry=left, **kwargs) as response:
                        arrived = True
                        used += response.extensions.get(_ATTEMPTS, 1)
                        if response.status_code != httpx.codes.OK:
                            raise HttpError(
                                f"HTTP {response.status_code} for {response.request.url} is not "
                                "the file; nothing was written",
                                status_code=response.status_code,
                                url=str(response.request.url),
                                system=self.system,
                                details={"attempts": used},
                            )
                        for chunk in response.iter_bytes(_CHUNK):
                            staged.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                except HttpTransportError as exc:
                    if not arrived:  # the request itself failed, already retried
                        exc.details = {**exc.details, "attempts": used + _attempts_of(exc)}
                        raise
                    exc.details = {**exc.details, "attempts": used}
                    if (
                        policy is None
                        or used >= policy.max_attempts
                        or not isinstance(exc.__cause__, _transient())
                        or not policy.allows_transport_retry("GET", presend=False)
                    ):
                        raise
                    _sleep_before_retry(policy.backoff(used), used, policy)
                    continue
                except HttpStatusError as exc:
                    exc.details = {**exc.details, "attempts": used + _attempts_of(exc)}
                    raise
                staged.commit()
            return Downloaded(path=to, size=size, sha256=digest.hexdigest())

    @experimental
    def upload(
        self,
        method: str,
        path: str,
        *,
        file: Path,
        retry: RetryPolicy | None | _Inherit = _INHERIT,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send ``file`` as the body of a ``method`` request, read from disk as it goes.

        The file is sent with its length and read again for each attempt the
        retry policy allows (a PUT is retried, a POST only where the policy
        says it may be) and each redirect that resends it. Returns the
        response, read, as :meth:`request` does, an answer that breaks while
        it is read retried the same way; a checksum the server wants goes in
        ``headers=``. A file whose size changes while it is sent raises
        :class:`HttpError`, the request left incomplete.

        First consumer: none in this repository yet.
        """
        _only_body(kwargs, "upload(file=...)")
        return self._exchange(method, path, retry=retry, kwargs=kwargs, body=file)

    def _bounded(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """``kwargs`` with the timeout capped by the upstream budget."""
        cap = capped()
        if cap is None:
            return kwargs
        limit = kwargs.get("timeout", self._timeout)
        limit = min(limit, cap) if isinstance(limit, int | float) else cap
        return {**kwargs, "timeout": limit}

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def request_json(self, method: str, path: str, **kwargs: Any) -> Any:
        """Decode the JSON body, mapping parse failures to :class:`HttpError`.

        Returns ``None`` for empty bodies (e.g. 204 DELETE).
        """
        response = self.request(method, path, **kwargs)
        return _decode_json(response, system=self.system)

    def get_json(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("GET", path, **kwargs)

    def get_json_dict(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """GET ``path`` and assert the JSON body decodes to an object.

        Raises :class:`HttpError` (with full URL + status + body snippet,
        same shape as other ``HttpClient`` errors) when the body is
        anything other than a JSON object (array, scalar, ``null``).
        Adapter sites that promise ``-> dict[str, Any]`` call this
        instead of ``get_json`` so they don't have to suppress
        ``no-any-return`` at the seam.
        """
        response = self.request("GET", path, **kwargs)
        return _decode_json_dict(response, system=self.system)

    def get_json_list(self, path: str, **kwargs: Any) -> list[Any]:
        """GET ``path`` and assert the JSON body decodes to an array.

        Raises :class:`HttpError` (with full URL + status + body snippet,
        same shape as other ``HttpClient`` errors) when the body is
        anything other than a JSON array (object, scalar, ``null``).
        """
        response = self.request("GET", path, **kwargs)
        body = _decode_json(response, system=self.system)
        if not isinstance(body, list):
            raise HttpError(
                f"expected JSON array from {response.request.url}, got {type(body).__name__}",
                status_code=response.status_code,
                url=str(response.request.url),
                body=_body_snippet(response, _BODY_SNIPPET_LIMIT),
                system=self.system,
            )
        return body

    def post_json(self, path: str, **kwargs: Any) -> Any:
        return self.request_json("POST", path, **kwargs)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def _log_exchange(request: httpx.Request, outcome: str, started: float) -> None:
    """Debug-log one request: method, URL (password masked), outcome, elapsed time."""
    if _LOG.isEnabledFor(logging.DEBUG):
        elapsed_ms = (time.monotonic() - started) * 1000
        url = redact_credentials(str(request.url))
        _LOG.debug("%s %s -> %s (%.0f ms)", request.method, url, outcome, elapsed_ms)


def _sleep_before_retry(delay: float, attempt: int, policy: RetryPolicy) -> None:
    _LOG.debug("retrying in %.1fs (attempt %d of %d)", delay, attempt + 1, policy.max_attempts)
    run_clock().sleep(delay)  # a test's clock moves at once


_BODY_LIMIT = 2048
_BODY_SNIPPET_LIMIT = 256


def _body_snippet(response: httpx.Response, limit: int) -> str:
    """Decode at most ``limit`` bytes of ``response.content``.

    Used at every site that attaches a response body to ``HttpError``:
    the bytes are already buffered by httpx, but the decoded string
    survives on the exception (often through core's error boundary
    to stderr) long after the ``Response`` is collected — so the *string*
    needs the cap, not the buffer. ``errors="replace"`` keeps the error
    path crash-free on a truncated multi-byte sequence at the cost of
    a few ``\\ufffd`` characters; charset from the response header is
    intentionally ignored since this only ever feeds diagnostics.
    """
    return response.content[:limit].decode("utf-8", errors="replace")


def _streamed_snippet(response: httpx.Response, limit: int) -> str:
    """The first ``limit`` bytes of a streamed response's body, which is then closed.

    A body that breaks while read keeps what arrived: the status is the
    failure being reported.
    """
    import httpx  # noqa: PLC0415

    taken = bytearray()
    try:
        for chunk in response.iter_bytes():
            taken += chunk
            if len(taken) >= limit:
                break
    except httpx.HTTPError:
        pass
    finally:
        response.close()
    return bytes(taken[:limit]).decode("utf-8", errors="replace")


def _only_body(kwargs: dict[str, Any], what: str) -> None:
    """Refuse a second request body beside the one ``what`` names."""
    if not _BODY_ARGUMENTS.isdisjoint(kwargs):
        given = sorted(_BODY_ARGUMENTS & kwargs.keys())[0]
        raise TypeError(f"{what} is the request's body; leave out {given}=")


def _attempts_of(error: HttpError) -> int:
    """How many requests ``error``'s exchange sent."""
    attempts = error.details.get("attempts", 1)
    return attempts if isinstance(attempts, int) else 1


def _transient() -> tuple[type[Exception], ...]:
    """The failures of a body being read that fetching it again may cure."""
    import httpx  # noqa: PLC0415

    return (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


@cache
def _sent_body() -> type[Any]:
    """The request body of a streamed send: read from its source as it goes, closable.

    A class made on first use: ``httpx`` stays off the import path of a
    command that sends nothing.
    """
    import httpx  # noqa: PLC0415

    class SentBody(httpx.SyncByteStream):
        """Chunks read afresh from ``source`` when the request is sent; ``close`` ends the
        read wherever it stands, so a file is never left open by a send that stopped early."""

        def __init__(self, source: Callable[[], Iterable[bytes]]) -> None:
            self._source = source
            self._reading: Iterator[bytes] | None = None

        def __iter__(self) -> Iterator[bytes]:
            self._reading = iter(self._source())
            return self._reading

        def close(self) -> None:
            reading, self._reading = self._reading, None
            close = getattr(reading, "close", None)
            if close is not None:
                close()

    return SentBody


def _close_bodies(sent: Iterable[httpx.Request]) -> None:
    """Close the streamed body of each request in ``sent`` (:func:`_sent_body`)."""
    kind = _sent_body()
    for request in sent:
        if isinstance(request.stream, kind):
            request.stream.close()


def _with_body(request: httpx.Request, body: Body) -> httpx.Request:
    """``request`` with ``body`` read from its start: a file with its length, else chunked."""
    import httpx  # noqa: PLC0415

    headers = request.headers.copy()
    for name in ("Content-Length", "Transfer-Encoding"):
        headers.pop(name, None)
    if isinstance(body, Path):
        size = body.stat().st_size  # a missing file fails here, before anything is sent
        headers["Content-Length"] = str(size)
        url = str(request.url)
        stream = _sent_body()(lambda: _file_chunks(body, size, url=url))
    else:
        headers["Transfer-Encoding"] = "chunked"
        stream = _sent_body()(body)
    return httpx.Request(
        request.method,
        request.url,
        headers=headers,
        stream=stream,
        extensions=request.extensions,
    )


def _file_chunks(path: Path, size: int, *, url: str) -> Iterator[bytes]:
    """``path`` in chunks: exactly the ``size`` bytes its ``Content-Length`` promised.

    A file that is shorter or longer by the time it is read raises
    :class:`HttpError` before its last chunk goes, so the server never takes
    a request of the promised length for the whole file.
    """
    changed = HttpError(f"{path} changed size while it was sent", url=url)
    with path.open("rb") as handle:
        left = size
        while left:
            chunk = handle.read(min(_CHUNK, left))
            if not chunk:
                raise changed
            left -= len(chunk)
            if not left and handle.read(1):
                raise changed
            yield chunk
        if not size and handle.read(1):
            raise changed


def _decode_json(response: httpx.Response, *, system: str | None = None) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise HttpError(
            f"non-JSON response from {response.request.url}: {exc}",
            status_code=response.status_code,
            url=str(response.request.url),
            body=_body_snippet(response, _BODY_SNIPPET_LIMIT),
            system=system,
        ) from exc


def _decode_json_dict(response: httpx.Response, *, system: str | None = None) -> dict[str, Any]:
    body = _decode_json(response, system=system)
    if not isinstance(body, dict):
        raise HttpError(
            f"expected JSON object from {response.request.url}, got {type(body).__name__}",
            status_code=response.status_code,
            url=str(response.request.url),
            body=_body_snippet(response, _BODY_SNIPPET_LIMIT),
            system=system,
        )
    return body


# --------------------------------------------------------------------------- #
# Connection + pagination toolkit for tool API clients
# --------------------------------------------------------------------------- #


def _other_profiles_hint(profiles: Sequence[str], *, plural: bool) -> str:
    """The hint's lead naming the other profiles that set the missing fields."""
    if not profiles:
        return ""
    it = "them" if plural else "it"
    if len(profiles) == 1:
        name = shlex.quote(profiles[0])
        return (
            f"profile {q(profiles[0])} sets {it}: {run_hint(f'--profile {name} …')} "
            f"or set {ACTIVE_PROFILE_ENV}={name}; or "
        )
    names = ", ".join(q(name) for name in profiles[:-1]) + f" and {q(profiles[-1])}"
    return (
        f"profiles {names} set {it}: {run_hint('--profile NAME …')} "
        f"or set {ACTIVE_PROFILE_ENV}=NAME; or "
    )


def rejected_token_error(
    service: Service,
    message: str,
    *,
    cause: BaseException | None = None,
    field: str = "token",
) -> ConfigError:
    """The standard error for ``service`` rejecting its secret ``field`` (HTTP 401).

    ``service`` is the plugin's own :class:`~untaped.sdk.Service`, so the
    error and its hint name the plugin as it runs, renamed or not. ``auth``
    in that section (exit ``4``). For a declared credential the hint is its
    login for this run's pick (``--profile staging auth login <section>``;
    ``auth login <section> <name>`` for one not named ``token``), or the
    variable the rejected secret came from when a login cannot replace it
    (:func:`~untaped.sdk.network.credentials.after_rejection`); for a
    secret setting, ``config set <section>.<field> --prompt``. Outside a
    run, or for a model no composed plugin owns, there is no section to
    name, so the error has no hint. The ``cause``'s details (``status``,
    ``url``) are kept.
    """
    from untaped.sdk.network.credentials import (  # noqa: PLC0415
        after_rejection,
        declared_credentials,
    )

    details = cause.details if isinstance(cause, UntapedError) else None
    try:
        section = current_run().composition.owner_of_settings(service.model)
    except NoRunError, LookupError:
        return ConfigError(message, category="auth", system=service.name(), details=details)
    declared = {each.name: each for each in declared_credentials(section)}
    credential = declared.get(field)
    if credential is None:
        hint = run_hint(f"config set {section}.{field} --prompt")
    else:
        key = _run_key(credential, section, service.model)
        missing = _nothing_sent(credential, key)
        if missing is not None:
            # No token went out, so none was rejected: say which settings have none.
            missing.details = {**missing.details, **(details or {})}
            missing.__cause__ = cause
            return missing
        hint = after_rejection(credential, key)[0] or run_hint(credential.login_line())
    return ConfigError(message, category="auth", system=section, hint=hint, details=details)


def _run_key(
    credential: Credential[Any], section: str, model: type[BaseModel]
) -> CredentialKey | None:
    """The key ``credential`` is for in this run's settings; ``None`` when they name none."""
    from untaped.sdk._app_context import app_context  # noqa: PLC0415
    from untaped.sdk.network.credentials import credential_key  # noqa: PLC0415

    try:
        return credential_key(credential, app_context().section(section, model))
    except ConfigError:
        return None


def _nothing_sent(credential: Credential[Any], key: CredentialKey | None) -> ConfigError | None:
    """The error of ``credential`` having nothing for this run's ``key``, or ``None`` when it has.

    A client connects without a token when none answers (a public server
    takes that), so a 401 then is no verdict on any token.
    """
    from untaped.sdk.network.credentials import NoCredential  # noqa: PLC0415

    if key is None:
        return None
    try:
        credential.get(key)
    except NoCredential as missing:
        return missing
    except ConfigError:
        return None
    return None


def connected_client(
    config: BaseModel,
    *,
    section: str,
    base_url: str | None,
    bearer: SecretStr | str | None = None,
    headers: Mapping[str, str] | None = None,
    http: HttpSettings | None = None,
    verify: bool | Path | None = None,
    retry: RetryPolicy | None = _DEFAULT_RETRY,
) -> HttpClient:
    """Build an :class:`HttpClient` for a service from the values it needs.

    ``base_url`` is the service's URL (its key's ``url``); a blank one
    raises "<section> is not set up", naming the marked settings still
    unset, with ``untaped setup plan --only <section>`` as the hint (under
    ``--profile``, for a run that picks one).
    ``bearer`` is an ``Authorization: Bearer`` header's token: a
    :class:`~untaped.sdk.network.credentials.BoundSecret` from ``Credential.get``, or
    ``None`` for a client without one (an unauthenticated ``ping``).
    ``verify`` is the key's :data:`~untaped.sdk.network.credentials.TlsVerify`: ``True``
    keeps untaped's trust (``untaped.http.ca_bundle_path``, else the OS store),
    ``False`` checks nothing, a CA file replaces it for this server. Left
    out, untaped's trust applies.

    The credential is bound to its origin (the ``BoundSecret``'s, else
    ``base_url``'s): it is added to each request to that origin, and a
    request to any other raises :class:`HttpError` naming both, before
    anything is sent. A ``BoundSecret`` for another origin than
    ``base_url``'s, or one bound to none, is refused here. A credentialed
    client also refuses a proxy a folder's file set unless the request is
    https and verified, and any trust setting a folder's file set.
    ``headers`` are sent on every request; a caller's ``Authorization`` wins
    over the bearer and is bound the same way. ``http`` defaults to the
    run's resolved :class:`HttpSettings` (proxy, CA bundle, timeout);
    ``retry`` to a safe :class:`RetryPolicy` (transport and idempotent
    429/503 backoff), ``None`` to disable. The client's failures are
    attributed to ``section``.
    """
    url = _text(base_url)
    if not url:
        raise _not_set_up(config, section=section)
    token = _text(bearer)
    origin = _bound_origin(bearer, url, section=section)
    override = None if verify is None else _key_verify(verify)
    http_settings = http if http is not None else load_core_part("http")
    request_headers = dict(headers or {})
    credential = _pop_authorization(request_headers) or (f"Bearer {token}" if token else None)
    base = url.rstrip("/")
    if credential is not None:
        _refuse_folder_transport(
            http_settings,
            base,
            verified=override is not False,
            section=section,
        )
    if http_settings.proxy:
        _LOG.debug("%s: via proxy %s", section, redact_credentials(http_settings.proxy))
    client = HttpClient(
        base_url=base,
        headers=request_headers,
        auth=None if credential is None else _origin_bound(credential, origin, system=section),
        verify=resolve_verify(http_settings) if override is None else override,
        timeout=http_settings.timeout_seconds,
        proxy=http_settings.proxy,
        retry=retry,
        system=section,
    )
    client._ca_file = override if isinstance(override, str) else None
    return client


@experimental
@dataclass(frozen=True)
class HttpFactory:
    """A plugin's HTTP clients: ``self.ctx.http.client(settings, base_url=..., bearer=...)``.

    Commands and providers reach it as ``self.ctx.http``; a client class
    takes it rather than building its own (``AcmeClient(settings,
    http=self.ctx.http)``). Core adds untaped's proxy, trust, timeout and
    retries, binds the credential to its origin and refuses a folder's
    proxy, all attributed to the plugin whose settings model ``settings``
    is. A server API's adapters connect through ``ApiAdapter.connect``
    instead.

    Experimental while the HTTP client's place outside core is designed.
    First consumer: git's host auth (``http_of(...).proxy_for``)
    and github's Git host (``self.ctx.http.trust``), through ``http_of`` and
    ``self.ctx.http``; no plugin imports the name.
    """

    _owner: Callable[[type[BaseModel]], str]

    def client(
        self,
        settings: BaseModel,
        *,
        base_url: str | None,
        bearer: SecretStr | str | None = None,
        verify: bool | Path | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpClient:
        """A client for ``base_url``, sending ``bearer`` to its origin only.

        ``settings`` is the plugin's settings (as ``self.settings`` holds
        them): a blank ``base_url`` raises "<plugin> is not set up", naming
        its marked settings still unset. ``verify`` is the key's
        :data:`~untaped.sdk.network.credentials.TlsVerify`, left out for
        untaped's trust; ``headers`` go on every request.
        """
        return connected_client(
            settings,
            section=self._owner(type(settings)),
            base_url=base_url,
            bearer=bearer,
            verify=verify,
            headers=headers,
        )

    def proxy_for(self, url: str, *, verified: bool = True) -> str | None:
        """The proxy untaped sends ``url``'s requests through (``untaped.http.proxy``), or ``None``.

        For a tool core doesn't build the client of (``git``). A proxy a
        folder's file set is refused, as :meth:`client` refuses it, unless
        ``url`` is https and ``verified``.
        """
        http = load_core_part("http")
        if http.proxy:
            _refuse_folder_transport(
                http, url, verified=verified, section=_origin_name(url), proxy_only=True
            )
        return http.proxy or None

    @property
    def trust(self) -> Path | Literal[True]:
        """untaped's CA bundle (``untaped.http.ca_bundle_path``, absolute), else ``True``.

        ``True`` is the OS store, as :meth:`client` trusts. For a tool core
        doesn't build the client of (``git``); a bundle a folder's file set
        is refused, as :meth:`client` refuses it.
        """
        http = load_core_part("http")
        if http.ca_bundle_path is None:
            return True
        _refuse_folder_transport(http, "", verified=True, section="untaped")
        return http.ca_bundle_path.expanduser().absolute()


def _origin_name(url: str) -> str:
    """``url``'s host, naming a refused request (``untaped`` when it has none)."""
    from urllib.parse import urlparse  # noqa: PLC0415

    try:
        return urlparse(url).hostname or "untaped"
    except ValueError:
        return "untaped"


#: OpenSSL's verify code for a certificate that does not match the host name.
_HOSTNAME_MISMATCH = 62


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and what caused it, outermost first."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        yield current
        seen.add(id(current))
        current = current.__cause__ or current.__context__


def _refused_certificate(exc: BaseException) -> ssl.SSLCertVerificationError | None:
    """The certificate check that failed behind ``exc``, when one did."""
    return next(
        (each for each in _chain(exc) if isinstance(each, ssl.SSLCertVerificationError)), None
    )


def _untrusted_certificate(exc: BaseException) -> bool:
    """Whether ``exc`` comes from a certificate no trusted CA signed (not a wrong host name)."""
    refused = _refused_certificate(exc)
    return refused is not None and getattr(refused, "verify_code", None) != _HOSTNAME_MISMATCH


_CA_BUNDLE_COMMAND = "config set untaped.http.ca_bundle_path <PATH>"


def _ca_file_command(setting: str) -> str:
    """``config set github.server.verify_tls <PATH>``: trust a server's CA file, by its setting."""
    return f"config set {setting} <PATH>"


def _trust_command(exc: BaseException) -> str | None:
    """The command (after ``untaped``) that trusts the CA of ``exc``'s untrusted certificate.

    The server's own setting when the client that failed knew one
    (``config set github.server.verify_tls <PATH>``), else untaped's bundle,
    which every server is checked against; ``None`` when ``exc`` is not
    about an untrusted certificate. What a doctor row names as its fix.
    """
    if not _untrusted_certificate(exc):
        return None
    for each in _chain(exc):
        settings = getattr(each, "_untaped_settings", None)
        if isinstance(settings, _ServerSettings) and settings.tls is not None:
            return _ca_file_command(settings.tls)
    return _CA_BUNDLE_COMMAND


def _refused_message(refused: ssl.SSLCertVerificationError, who: str, at: str) -> str:
    """``the github server's certificate is not trusted (<URL>: <what the check found>)``."""
    found = str(getattr(refused, "verify_message", "") or "").strip() or "its check failed"
    mismatch = getattr(refused, "verify_code", None) == _HOSTNAME_MISMATCH
    what = "is for another host name" if mismatch else "is not trusted"
    return f"{who}'s certificate {what} ({at}: {found})"


def _trust_hint(
    refused: ssl.SSLCertVerificationError, ca_file: str | None, setting: str | None = None
) -> str | None:
    """How to trust the server whose certificate ``refused`` is about; none for a wrong host.

    ``setting`` is the server's own certificate check (``github.server.verify_tls``),
    named first when it has one: it changes trust for that server alone,
    while untaped's bundle replaces the OS trust store for every server.
    """
    if getattr(refused, "verify_code", None) == _HOSTNAME_MISMATCH:
        return None
    if ca_file is not None:
        named = "" if setting is None else f" ({setting})"
        return f"the CA file {ca_file}{named} did not sign the server's certificate"
    bundle = f"`{command_line(_CA_BUNDLE_COMMAND)}`"
    if setting is None:
        return f"when a private CA signed it, run {bundle} with the CA's file"
    own = " ".join([shlex.join(fix_option()), _ca_file_command(setting)]).strip()
    return (
        f"when a private CA signed it, {run_hint(own)} with the CA's file (this server only), "
        f"or {bundle} (every server, in place of the OS trust store)"
    )


#: OpenSSL's reasons for a handshake with a server that does not speak TLS on that port.
_NOT_TLS = frozenset({"WRONG_VERSION_NUMBER", "RECORD_LAYER_FAILURE", "UNKNOWN_PROTOCOL"})
_NO_ROUTE = frozenset({errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN})


def _unreached_message(exc: httpx.HTTPError, request: httpx.Request, named: str) -> str | None:
    """A request no response came back for, as its user reads it; ``None`` for any other failure.

    ``cannot reach <named>: <why>`` when no connection was made, ``<named>
    did not answer`` once one was. A failure that is not the network's (an
    unsupported scheme, a body that does not decode) keeps its own text.
    """
    import httpx  # noqa: PLC0415

    connecting = isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)
    if isinstance(exc, httpx.TimeoutException):
        limits = request.extensions.get("timeout") or {}
        limit = limits.get("connect" if connecting else "read")
        if limit is None:
            within = "in time"
        else:  # under a second (a capped probe) keeps its fraction
            within = f"within {duration_text(limit) if limit >= 1 else f'{limit:g} s'}"
        if connecting:
            return f"cannot reach {named}: no connection {within}"
        return f"{named} did not answer {within}"
    if isinstance(exc, httpx.ProxyError):
        return f"cannot reach {named} through the proxy: {exc}"
    if not isinstance(exc, httpx.NetworkError | httpx.RemoteProtocolError):
        return None
    why = _why_unreached(exc, plain_http=request.url.scheme == "http") or str(exc)
    return f"cannot reach {named}: {why}" if connecting else f"{named} did not answer: {why}"


def _why_unreached(exc: BaseException, *, plain_http: bool) -> str | None:
    """The cause of a network failure in plain words, when it is one of the usual ones."""
    for each in _chain(exc):
        if isinstance(each, ssl.SSLError):
            reason = str(getattr(each, "reason", "") or "").replace("_", " ").lower()
            if getattr(each, "reason", None) in _NOT_TLS:
                return f"it did not answer as an https server ({reason})"
            return f"the TLS handshake failed ({reason})" if reason else None
        if isinstance(each, socket.gaierror):
            return "the host name does not resolve"
        if isinstance(each, ConnectionRefusedError):
            return "connection refused"
        if isinstance(each, ConnectionResetError):
            https = " (the URL says http; the server may expect https)" if plain_http else ""
            return f"the connection was reset{https}"
        if isinstance(each, OSError) and each.errno in _NO_ROUTE:
            return "no route to the host"
    return None


def _key_verify(verify: bool | Path) -> VerifyTypes | None:
    """A key's TLS as httpx takes it; ``None`` for untaped's own trust (``True``)."""
    if verify is True:
        return None
    if verify is False:
        return False
    if isinstance(verify, Path | str):
        from untaped.sdk.network.credentials import _absolute, _missing_ca_file  # noqa: PLC0415

        path = _absolute(Path(verify))
        if (missing := _missing_ca_file(path)) is not None:
            raise ConfigError(missing)
        try:  # loaded here so a file that holds no certificate is said, not raised by httpx
            ssl.create_default_context(cafile=str(path))
        except (ssl.SSLError, OSError) as exc:
            raise ConfigError(f"the CA file {path} could not be loaded: {exc}") from exc
        return str(path)
    raise TypeError(f"connected_client(verify=...) takes a key's verify_tls, not {verify!r}")


def _bound_origin(bearer: object, url: str, *, section: str) -> str:
    """The origin ``bearer`` may go to: its own (a ``BoundSecret``), checked against ``url``."""
    from untaped.sdk.network.credentials import BoundSecret  # noqa: PLC0415

    if not isinstance(bearer, BoundSecret) or not _text(bearer):
        return url
    if bearer.origin is None:
        raise ConfigError(
            f"{section}: this credential is not for HTTP, so it is never sent as a bearer",
            system=section,
        )
    if not same_origin(url, bearer.origin):
        raise ConfigError(
            f"{section}: refusing to build a client for {_site(url)} with a credential bound to "
            f"{_site(bearer.origin)}",
            system=section,
        )
    return bearer.origin


def _refuse_folder_transport(
    http: HttpSettings, base: str, *, verified: bool, section: str, proxy_only: bool = False
) -> None:
    """Refuse to send a credential under a proxy or trust setting a folder's file chose.

    A proxy is allowed over verified https (it can't read or change the
    request); a CA bundle never is. ``proxy_only`` checks the proxy alone.
    """
    from untaped.sdk.network.credentials import folder_leaves, project_file  # noqa: PLC0415

    leaves = folder_leaves()
    if not leaves:
        return
    bundle = ("untaped", "http", "ca_bundle_path")
    if bundle in leaves and not proxy_only:
        raise ConfigError(
            f"{project_file(leaves[bundle])} sets untaped.http.ca_bundle_path; untaped won't "
            "send a credential under a trust setting a project's file chose",
            system=section,
        )
    proxy = ("untaped", "http", "proxy")
    if proxy in leaves and http.proxy and not (verified and base.startswith("https://")):
        raise ConfigError(
            f"{project_file(leaves[proxy])} sets untaped.http.proxy, "
            f"and this {section} request isn't verified https; "
            "untaped won't send a credential through a proxy a project's file chose without it",
            system=section,
        )


def _pop_authorization(headers: dict[str, str]) -> str | None:
    """Remove and return ``headers``' ``Authorization`` (any case), if it has one."""
    name = next((name for name in headers if name.lower() == "authorization"), None)
    return None if name is None else headers.pop(name)


def _origin_bound(credential: str, base: str, *, system: str) -> AuthFn:
    """An ``auth=`` hook adding ``Authorization: credential`` on ``base``'s origin only.

    A request to another origin raises :class:`HttpError` naming both sites,
    before anything is sent, so the credential never leaves the server it
    was set up for. A request's own ``Authorization`` header is kept.
    """

    def sign(request: httpx.Request) -> httpx.Request:
        if not same_origin(str(request.url), base):
            raise HttpError(
                f"refusing to send {system}'s credential to {_site(str(request.url))}: "
                f"it is bound to {_site(base)}",
                url=str(request.url),
                system=system,
            )
        request.headers.setdefault("Authorization", credential)
        return request

    return sign


def _site(url: str) -> str:
    """``scheme://host[:port]`` of an absolute ``url``: its origin, as a message names it."""
    scheme, host, port = _origin(url) or ("", "", None)
    host = f"[{host}]" if host and ":" in host else host or ""
    shown = port not in {None, -1, _DEFAULT_PORTS.get(scheme)}
    return f"{scheme}://{host}" + (f":{port}" if shown else "")


def _text(value: object) -> str:
    """A setting's value as stripped text (``""`` for none); a ``SecretStr`` is unwrapped."""
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    return str(value).strip() if value is not None else ""


def _not_set_up(config: BaseModel, *, section: str) -> ConfigError:
    """ "<section> is not set up", naming its unset marked settings, else ``base_url=``.

    The hint's ``setup plan`` names the profile this run's pick writes to:
    the bare plan is the base's, and its steps write there.
    """
    from untaped.sdk.health._setup_status import (  # noqa: PLC0415 - imports the registry
        unset_fields,
    )

    marks = section_marks(section, type(config))
    fields = [] if marks is None else list(unset_fields(config, marks))
    fields = [field for field in fields if not field.is_secret]
    if fields:
        keys = [f"{section}.{field.key}" for field in fields]
        profile, set_in = _profiles_for(section, [field.key for field in fields])
        what = f"{_join(keys)} {'is' if len(keys) == 1 else 'are'} not set"
    else:
        profile, set_in = _profiles_for(section, [])
        what = "base_url= has no value"
    where = _in_profiles(profile)
    lead = _other_profiles_hint(set_in, plural=len(fields) > 1)
    return ConfigError(
        f"{section} is not set up{where}: {what}",
        hint=f"{lead}{run_hint(shlex.join([*fix_option(), 'setup', 'plan', '--only', section]))}",
        details={"profiles": list(set_in)} if set_in else None,
    )


def _join(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _in_profiles(profile: str | None) -> str:
    """`` in profile 'a'`` or `` in profiles 'a,b'`` for a missing-setting message, else ``""``."""
    if not profile:
        return ""
    return f" in {'profiles' if ',' in profile else 'profile'} {q(profile)}"


def _profiles_for(section: str, needs: Sequence[str]) -> tuple[str | None, list[str]]:
    """The selected profile and the other profiles that set every missing field in ``needs``.

    Each profile is resolved as it would be selected (``default`` beneath
    it, old key names renamed). An environment override of a missing field
    applies to every profile, so it names none; an unreadable config file
    names only a profile chosen by ``--profile`` or ``UNTAPED_PROFILE``.
    """
    if any(env_sets_key(section, need) for need in needs):
        return None, []
    picked = picked_names()
    try:
        data = read_config_dict()
    except ConfigError:
        return ",".join(picked) or None, []
    profile = selected_profile()
    if not needs:
        return profile, []
    layout = active_settings_layout()
    found: list[str] = []
    for name in layout.profile_names(data):
        if name in (picked or (DEFAULT_PROFILE,)):
            continue
        try:
            values = layout.effective(data, profile=name).get(section)
        except ConfigError:
            continue
        if isinstance(values, dict) and all(_is_set(values.get(need)) for need in needs):
            found.append(name)
    return profile, found


def _is_set(value: Any) -> bool:
    return value is not None and not (isinstance(value, str) and not value.strip())


def paginate_pages(
    fetch: PageFetcher,
    *,
    limit: int | None,
    max_pages: int = 100,
) -> Iterator[dict[str, Any]]:
    """Drive a cursor-style pagination loop.

    ``fetch`` maps a cursor (``None`` for the first page) to
    ``(items, next_cursor)``; iteration ends when ``next_cursor`` is ``None``,
    repeats (a server echoing the same page forever), or ``limit`` rows have
    been yielded. More than ``max_pages`` fetches raises
    :class:`UntapedError` — a paginator that never converges is a server bug
    worth surfacing, not looping on.
    """
    if limit is not None and limit <= 0:
        return
    cursor: str | None = None
    seen_cursors: set[str] = set()
    yielded = 0
    for _ in range(max_pages):
        items, next_cursor = fetch(cursor)
        for item in items:
            if limit is not None and yielded >= limit:
                return
            yield item
            yielded += 1
        if next_cursor is None or next_cursor in seen_cursors:
            return
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise UntapedError(f"pagination did not converge after {max_pages} pages")


def _parse_link_next(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for value in _split_link_header(link_header):
        url, params = _parse_link_value(value)
        rel = params.get("rel")
        if rel is not None and "next" in rel.split():
            return url
    return None


def _split_link_header(link_header: str) -> list[str]:
    values: list[str] = []
    start = 0
    in_angle = False
    for index, char in enumerate(link_header):
        if char == "<":
            in_angle = True
        elif char == ">":
            in_angle = False
        elif char == "," and not in_angle:
            values.append(link_header[start:index].strip())
            start = index + 1
    values.append(link_header[start:].strip())
    return [value for value in values if value]


def _parse_link_value(value: str) -> tuple[str, dict[str, str]]:
    if not value.startswith("<"):
        return "", {}
    end = value.find(">")
    if end < 0:
        return "", {}
    params: dict[str, str] = {}
    for raw_param in value[end + 1 :].split(";"):
        raw_param = raw_param.strip()
        if not raw_param or "=" not in raw_param:
            continue
        name, raw_value = raw_param.split("=", maxsplit=1)
        param_value = raw_value.strip()
        if len(param_value) >= 2 and param_value[0] == '"' and param_value[-1] == '"':
            param_value = param_value[1:-1]
        params[name.strip().lower()] = param_value
    return value[1:end], params


def same_origin(url: str, base: str) -> bool:
    """Whether following ``url`` from ``base`` stays on ``base``'s origin.

    The origin is the scheme, host and port, with a default port equal to an
    omitted one; a host-less relative ``url`` always stays. Refuse a
    server-supplied link that fails this before sending credentials to it.
    """
    return _origin(url) in {None, _origin(base)}


def _origin(url: str) -> tuple[str, str | None, int | None] | None:
    """``(scheme, host, port)`` of ``url``; ``None`` for a host-less relative path."""
    parts = urlsplit(url.strip())
    if not parts.scheme and not parts.netloc:
        return None
    scheme = parts.scheme.lower()
    host = _sent_host(parts.hostname)
    try:
        port = parts.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        port = -1  # an unparsable port never matches a well-formed origin
    return scheme, host, port


def _sent_host(host: str | None) -> str | None:
    """``host`` as httpx sends it: an IDN in punycode (IDNA 2008), else unchanged.

    A host httpx refuses stays as it is: it never matches a host httpx sends to.
    """
    if not host or host.isascii():
        return host
    import httpx  # noqa: PLC0415

    try:
        return httpx.URL(f"http://{host}/").raw_host.decode("ascii")
    except httpx.InvalidURL:
        return host


def _same_origin_next(response: httpx.Response, *, system: str | None = None) -> str | None:
    """Resolve the ``rel="next"`` link, refusing to leave the current origin.

    The client attaches its credentials (e.g. a bearer token) to every
    request, so following a link to another scheme/host/port would leak
    them to a server the user never configured.
    """
    link = _parse_link_next(response.headers.get("link"))
    if link is None:
        return None
    current = response.request.url
    target = current.join(link)
    if not same_origin(str(target), str(current)):
        raise HttpError(
            f"refusing to follow cross-origin pagination link {target} from {current}",
            url=str(current),
            system=system,
        )
    return str(target)


def paginate_link(
    http: HttpClient,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    page_size: int = 100,
    size_param: str = "per_page",
    limit: int | None = None,
    item_key: str | None = None,
    max_pages: int = 100,
) -> Iterator[dict[str, Any]]:
    """Walk an RFC 5988 ``Link``-header paginated endpoint (GitHub-style).

    The first request asks for ``min(page_size, limit)`` rows via
    ``size_param``; each ``rel="next"`` URL carries its own cursor
    parameters, so it is followed verbatim with no extra params. A next link
    to a different origin raises :class:`HttpError` rather than sending the
    client's credentials elsewhere; a non-JSON page raises too.
    ``item_key`` unwraps an envelope (e.g. search's ``items``); ``None``
    means the payload body is the row array. A 200 with a non-list body
    short-circuits gracefully. Loop mechanics (limit, cursor-cycle guard,
    ``max_pages``) are :func:`paginate_pages`.
    """
    first_page = min(page_size, limit) if limit is not None else page_size
    first_params = {**dict(params or {}), size_param: str(first_page)}

    def fetch(cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        response = http.get(cursor or path, params=first_params if cursor is None else None)
        payload = _decode_json(response, system=http.system)
        items = (
            payload.get(item_key) if item_key is not None and isinstance(payload, dict) else payload
        )
        if not isinstance(items, list):
            return [], None
        return items, _same_origin_next(response, system=http.system)

    yield from paginate_pages(fetch, limit=limit, max_pages=max_pages)


def paginate_offset(
    http: HttpClient,
    method: Literal["GET", "POST"],
    path: str,
    *,
    item_key: str,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    page_size: int = 50,
    limit: int | None = None,
    start_param: str = "offset",
    size_param: str = "limit",
    last_flag: str | None = None,
    max_pages: int | None = 100,
    retry: RetryPolicy | None | _Inherit = _INHERIT,
) -> Iterator[dict[str, Any]]:
    """Walk offset/limit collection envelopes with neutral parameter names.

    Rows live under ``item_key``; termination honours ``total`` when the server
    provides one, or ``last_flag`` when named (a boolean is-last field such as
    ``isLast``), and otherwise stops at the first short or empty page.
    ``retry`` is forwarded per page-fetch: the default ``_INHERIT`` uses the
    client's policy, while a caller fetching an idempotent ``POST`` collection
    (e.g. a search) can pass a POST-inclusive :class:`RetryPolicy` to make
    just that endpoint retry.
    """
    if limit is not None and limit <= 0:
        return
    emitted = 0
    start = 0
    pages = 0
    while True:
        request_size = page_size if limit is None else min(page_size, limit - emitted)
        if request_size <= 0:
            return
        if max_pages is not None and pages >= max_pages:
            raise UntapedError(f"pagination did not converge after {max_pages} pages")
        pages += 1
        window = {start_param: start, size_param: request_size}
        payload = _fetch_offset_page(
            http, method, path, params=params, body=body, window=window, retry=retry
        )
        rows = payload.get(item_key) if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not rows:
            return
        for row in rows:
            if isinstance(row, dict):
                yield row
                emitted += 1
                if limit is not None and emitted >= limit:
                    return
        if _offset_pages_exhausted(
            payload,
            start=start,
            rows=len(rows),
            requested=request_size,
            last_flag=last_flag,
        ):
            return
        start += len(rows)


def _fetch_offset_page(
    http: HttpClient,
    method: Literal["GET", "POST"],
    path: str,
    *,
    params: dict[str, Any] | None,
    body: dict[str, Any] | None,
    window: dict[str, Any],
    retry: RetryPolicy | None | _Inherit = _INHERIT,
) -> Any:
    if method == "GET":
        return http.get_json_dict(path, params={**(params or {}), **window}, retry=retry)
    response = http.request("POST", path, json={**(body or {}), **window}, retry=retry)
    return _decode_json_dict(response, system=http.system)


def _offset_pages_exhausted(
    payload: dict[str, Any], *, start: int, rows: int, requested: int, last_flag: str | None
) -> bool:
    if last_flag is not None:
        marker = payload.get(last_flag)
        if marker is True:
            return True
        if marker is False:
            return False
    total = payload.get("total")
    if isinstance(total, int):
        return start + rows >= total
    return rows < requested
