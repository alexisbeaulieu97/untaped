"""A request no response came back for: the user's fact first, the cause kept beside it.

``cannot reach the demo server at <URL>: connection refused`` when no
connection was made, ``... did not answer`` once one was; the hint names
what to check. The failure's own text stays in ``details["cause"]``. The
transport is patched rather than mocked with ``respx``, which replaces an
exception's cause.
"""

from __future__ import annotations

import socket
import ssl
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from untaped.runtime.settings import HttpSettings
from untaped.sdk.diagnostic import format_error
from untaped.sdk.errors import ErrorCategory, HttpError, HttpTransportError, attribution
from untaped.sdk.network.http import HttpClient, connected_client

pytestmark = pytest.mark.usefixtures("_isolated_config")

_URL = "https://api.example.com"


class _Settings(BaseModel):
    """Nothing marked: the client's values are passed in."""


def _ssl_error(reason: str) -> ssl.SSLError:
    error = ssl.SSLError(1, f"[SSL: {reason}] handshake")
    error.reason = reason
    return error


_Fail = Callable[..., HttpTransportError]


@pytest.fixture
def fail(monkeypatch: pytest.MonkeyPatch) -> _Fail:
    """The error of a GET whose transport raises ``raised`` (from ``cause``, when given)."""

    def run(
        raised: httpx.HTTPError,
        cause: BaseException | None = None,
        *,
        url: str = _URL,
        client: HttpClient | None = None,
        **settings: Any,
    ) -> HttpTransportError:
        def refuse(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            raise raised from cause

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        made = client or connected_client(
            _Settings(),
            section="demo",
            base_url=url,
            http=HttpSettings(**settings),
            retry=None,
        )
        with made, pytest.raises(HttpTransportError) as caught:
            made.get("/x")
        return caught.value

    return run


@pytest.mark.parametrize(
    ("raised", "cause", "said"),
    [
        (
            httpx.ConnectError("[Errno 111] Connection refused"),
            ConnectionRefusedError(111, "Connection refused"),
            "cannot reach the demo server at https://api.example.com: connection refused",
        ),
        (
            httpx.ConnectError("[Errno -2] Name or service not known"),
            socket.gaierror(-2, "Name or service not known"),
            "cannot reach the demo server at https://api.example.com: "
            "the host name does not resolve",
        ),
        (
            httpx.ConnectError("[Errno 101] Network is unreachable"),
            OSError(101, "Network is unreachable"),
            "cannot reach the demo server at https://api.example.com: no route to the host",
        ),
        (
            httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1010)"),
            _ssl_error("WRONG_VERSION_NUMBER"),
            "cannot reach the demo server at https://api.example.com: "
            "it did not answer as an https server (wrong version number)",
        ),
        (
            httpx.ConnectError("[SSL: TLSV1_ALERT_PROTOCOL_VERSION] alert (_ssl.c:1010)"),
            _ssl_error("TLSV1_ALERT_PROTOCOL_VERSION"),
            "cannot reach the demo server at https://api.example.com: "
            "the TLS handshake failed (tlsv1 alert protocol version)",
        ),
        (
            httpx.ReadError("[Errno 104] Connection reset by peer"),
            ConnectionResetError(104, "Connection reset by peer"),
            "the demo server at https://api.example.com did not answer: the connection was reset",
        ),
        (
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            None,
            "the demo server at https://api.example.com did not answer: "
            "Server disconnected without sending a response.",
        ),
        (
            httpx.ConnectError("All connection attempts failed"),
            None,
            "cannot reach the demo server at https://api.example.com: "
            "All connection attempts failed",
        ),
    ],
)
def test_a_server_that_gave_no_response_is_named_with_why_in_plain_words(
    fail: _Fail, raised: httpx.HTTPError, cause: BaseException | None, said: str
) -> None:
    error = fail(raised, cause)

    assert str(error) == said
    assert error.details["cause"] == str(raised)  # the failure's own text is kept
    assert error.category is ErrorCategory.UNAVAILABLE
    assert error.hint == "check demo's URL setting and that the server is up"
    assert error.url == "https://api.example.com/x"
    # The message names the server, so the request's URL is not repeated after it.
    assert format_error(error).splitlines()[0] == said


def test_a_reset_on_an_http_url_says_the_server_may_expect_https(fail: _Fail) -> None:
    error = fail(
        httpx.ReadError("[Errno 104] Connection reset by peer"),
        ConnectionResetError(104, "Connection reset by peer"),
        url="http://api.example.com",
    )

    assert str(error) == (
        "the demo server at http://api.example.com did not answer: the connection was reset "
        "(the URL says http; the server may expect https)"
    )


def test_a_timeout_says_how_long_was_waited_and_for_what(fail: _Fail) -> None:
    connecting = fail(httpx.ConnectTimeout("timed out"), timeout_seconds=7)
    waiting = fail(httpx.ReadTimeout("The read operation timed out"), timeout_seconds=7)

    assert str(connecting) == (
        "cannot reach the demo server at https://api.example.com: no connection within 7 s"
    )
    assert str(waiting) == "the demo server at https://api.example.com did not answer within 7 s"
    assert waiting.details["cause"] == "The read operation timed out"


def test_a_server_under_a_path_is_named_as_it_was_set(fail: _Fail) -> None:
    error = fail(
        httpx.ConnectError("[Errno 111] Connection refused"),
        ConnectionRefusedError(111, "Connection refused"),
        url="https://example.com/kite/",
    )

    assert str(error) == "cannot reach the demo server at https://example.com/kite: " + (
        "connection refused"
    )


def test_a_proxied_client_says_its_requests_go_through_the_proxy(fail: _Fail) -> None:
    error = fail(
        httpx.ConnectError("[Errno 111] Connection refused"),
        ConnectionRefusedError(111, "Connection refused"),
        proxy="http://proxy.example.com:3128",
    )

    assert error.hint == (
        "check demo's URL setting and that the server is up; "
        "its requests go through untaped.http.proxy"
    )


def test_a_client_of_no_service_names_the_url_and_gives_no_hint(fail: _Fail) -> None:
    error = fail(
        httpx.ConnectError("[Errno 111] Connection refused"),
        ConnectionRefusedError(111, "Connection refused"),
        client=HttpClient(base_url=_URL),
    )

    assert str(error) == "cannot reach the server at https://api.example.com: connection refused"
    assert error.hint is None


def test_a_failure_that_is_not_the_networks_keeps_its_own_text(fail: _Fail) -> None:
    error = fail(httpx.DecodingError("the body does not decode"))

    assert str(error) == "the body does not decode"
    assert "cause" not in error.details
    assert error.hint is None
    assert format_error(error) == "the body does not decode for https://api.example.com/x"


def test_a_plugins_mapping_of_it_keeps_the_server_named_once(fail: _Fail) -> None:
    error = fail(
        httpx.ConnectError("[Errno 111] Connection refused"),
        ConnectionRefusedError(111, "Connection refused"),
    )

    mapped = HttpError(str(error), url=error.url, **attribution(error))

    assert format_error(mapped) == (
        "cannot reach the demo server at https://api.example.com: connection refused\n"
        "hint: check demo's URL setting and that the server is up"
    )
