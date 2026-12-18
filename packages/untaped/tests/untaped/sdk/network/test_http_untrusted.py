"""A certificate untaped does not trust: said once, with the setting that trusts it.

Trying again cannot make a certificate trusted, so the request is not
retried; the message says whose certificate and what its check found, never
OpenSSL's line, and the hint names ``untaped.http.ca_bundle_path`` for a
client on untaped's trust, and the CA file for a client on its key's. A
certificate for another host name is not a question of trust: no hint. A
server API block's client names its server's own setting first
(``test_server_api_unreached.py``).
"""

from __future__ import annotations

import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any

import certifi
import httpx
import pytest
from pydantic import BaseModel

from untaped.runtime.settings import HttpSettings
from untaped.sdk.errors import HttpTransportError
from untaped.sdk.network.http import connected_client

pytestmark = pytest.mark.usefixtures("_isolated_config")

_URL = "https://api.example.com"
_UNKNOWN_ISSUER = 20
_HOSTNAME_MISMATCH = 62
#: What OpenSSL's check says for each code.
_FOUND = {
    _UNKNOWN_ISSUER: "unable to get local issuer certificate",
    _HOSTNAME_MISMATCH: "Hostname mismatch, certificate is not valid for 'api.example.com'.",
}


class _Settings(BaseModel):
    """Nothing marked: the client's values are passed in."""


@pytest.fixture
def failure(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., tuple[HttpTransportError, int]]:
    """A request to a server whose certificate fails its check: the error and the tries."""

    def fail(code: int, **client: Any) -> tuple[HttpTransportError, int]:
        tries: list[httpx.Request] = []

        def refuse(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            tries.append(request)
            cause = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate")
            cause.verify_code = code
            cause.verify_message = _FOUND[code]
            raise httpx.ConnectError(str(cause), request=request) from cause

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        made = connected_client(
            _Settings(), section="demo", base_url=_URL, http=HttpSettings(), **client
        )
        with made, pytest.raises(HttpTransportError) as caught:
            made.get("/x")
        return caught.value, len(tries)

    return fail


_Failure = Callable[..., tuple[HttpTransportError, int]]


def test_an_untrusted_certificate_is_not_tried_again_and_names_the_ca_setting(
    failure: _Failure,
) -> None:
    error, calls = failure(_UNKNOWN_ISSUER)

    assert calls == 1
    assert error.details["attempts"] == 1
    assert str(error) == (
        "the demo server's certificate is not trusted (https://api.example.com: "
        "unable to get local issuer certificate)"
    )
    assert error.details["cause"] == "[SSL: CERTIFICATE_VERIFY_FAILED] certificate"
    assert error.hint == (
        "when a private CA signed it, run "
        "`untaped config set untaped.http.ca_bundle_path <PATH>` with the CA's file"
    )


def test_a_client_on_its_keys_ca_file_names_that_file(failure: _Failure, tmp_path: Path) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_bytes(Path(certifi.where()).read_bytes())

    error, calls = failure(_UNKNOWN_ISSUER, verify=ca)

    assert calls == 1
    assert error.hint == f"the CA file {ca} did not sign the server's certificate"


def test_a_certificate_for_another_host_name_gets_no_trust_hint(failure: _Failure) -> None:
    error, calls = failure(_HOSTNAME_MISMATCH)

    assert calls == 1
    assert str(error) == (
        "the demo server's certificate is for another host name (https://api.example.com: "
        "Hostname mismatch, certificate is not valid for 'api.example.com'.)"
    )
    assert error.hint is None
