"""A server the block cannot reach, or whose certificate untaped does not trust.

The failure is the user's fact whether detection or a call met it: the
server named by its URL, and a hint naming the plugin's own settings
(``toy.server.url``, ``toy.server.verify_tls``). The doctor row carries the
same fix; offline, it says the last detection failed and why. The transport
is patched rather than mocked with ``respx``, which replaces an exception's
cause.
"""

from __future__ import annotations

import json
import ssl
from collections.abc import Callable
from typing import Annotated, Any, Protocol

import httpx
import pytest
from pydantic import BaseModel, Field, HttpUrl

from core_test_support.server_api import Get, Item, Toy, ToyVersion, configured, detect
from untaped.sdk import Command, Output, Plugin, key
from untaped.sdk.health import NeedsSetup
from untaped.sdk.network import ApiAdapter, Credential, CredentialKey, ServerApi
from untaped.sdk.testing import Install

Installer = Callable[..., Install]

_UNKNOWN_ISSUER = 20


def _refused() -> httpx.HTTPError:
    try:
        raise ConnectionRefusedError(111, "Connection refused")
    except ConnectionRefusedError as cause:
        error = httpx.ConnectError("[Errno 111] Connection refused")
        error.__cause__ = cause
        return error


def _untrusted() -> httpx.HTTPError:
    cause = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate")
    cause.verify_code = _UNKNOWN_ISSUER
    cause.verify_message = "unable to get local issuer certificate"
    error = httpx.ConnectError(
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local "
        "issuer certificate (_ssl.c:1082)"
    )
    error.__cause__ = cause
    return error


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Callable[[httpx.HTTPError], list[str]]:
    """Make every request fail with one error; returns the paths that were asked."""

    def fail_with(error: httpx.HTTPError) -> list[str]:
        asked: list[str] = []

        def refuse(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            asked.append(request.url.path)
            raise error

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
        return asked

    return fail_with


def test_a_server_detection_cannot_reach_is_the_users_fact_with_its_setting(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    transport(_refused())

    ran = install(Toy, settings=configured()).cli("toy get --name a --format json")

    assert ran.exit == 5
    error = json.loads(ran.stderr[-1])
    assert error["message"] == (
        "cannot reach the toy server at https://toy.example.com: connection refused"
    )
    assert error["hint"] == (
        "check toy.server.url (run `untaped config get toy.server.url`) and that the server is up"
    )
    assert (error["category"], error["system"]) == ("unavailable", "toy")
    assert error["details"]["server"] == "https://toy.example.com"
    assert error["details"]["cause"] == "[Errno 111] Connection refused"


def test_the_hints_command_reads_under_the_runs_pick(
    install: Installer,
    transport: Callable[[httpx.HTTPError], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport(_refused())
    toy = install(Toy, settings=configured())
    assert toy.cli("profile create lab").exit == 0
    monkeypatch.setenv("UNTAPED_PROFILE", "lab")

    ran = toy.run(Get(name="a"))

    assert ran.stderr[-1] == (
        "hint: check toy.server.url (run `untaped --profile lab config get toy.server.url`) "
        "and that the server is up"
    )


def test_an_untrusted_certificate_names_the_servers_own_setting_first(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    asked = transport(_untrusted())

    ran = install(Toy, settings=configured()).run(Get(name="a"))

    assert ran.exit == 5
    assert asked == ["/about"]  # trying again cannot make a certificate trusted
    assert ran.stderr[-2:] == [
        "error: the toy server's certificate is not trusted (https://toy.example.com: "
        "unable to get local issuer certificate)",
        "hint: when a private CA signed it, run `untaped config set toy.server.verify_tls "
        "<PATH>` with the CA's file (this server only), or `untaped config set "
        "untaped.http.ca_bundle_path <PATH>` (every server, in place of the OS trust store)",
    ]


def _server_api_row(installed: Install, name: str) -> dict[str, Any]:
    ran = installed.cli(["doctor", "--format", "json", "--online"])
    return next(row for row in json.loads(ran.stdout) if row["check"] == f"{name}.server-api")


def test_the_doctor_row_of_an_untrusted_certificate_carries_the_same_fix(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    transport(_untrusted())

    row = _server_api_row(install(Toy, settings=configured()), "toy")

    assert row["status"] == "warn"
    assert row["detail"] == (
        "not checked: the toy server's certificate is not trusted (https://toy.example.com: "
        "unable to get local issuer certificate)"
    )
    assert row["fix"][-4:] == ["config", "set", "toy.server.verify_tls", "<PATH>"]


def test_the_doctor_row_of_a_server_it_cannot_reach_names_no_fix(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    transport(_refused())

    row = _server_api_row(install(Toy, settings=configured()), "toy")

    assert row["detail"] == (
        "not checked: cannot reach the toy server at https://toy.example.com: connection refused"
    )
    assert row["fix"] is None


def test_offline_the_row_says_the_last_detection_failed_and_why(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    transport(_untrusted())
    toy = install(Toy, settings=configured())
    assert toy.run(Get(name="a")).exit == 5

    ran = toy.cli(["doctor", "--format", "json"])
    row = next(row for row in json.loads(ran.stdout) if row["check"] == "toy.server-api")

    assert row["status"] == "warn"
    assert row["detail"] == (
        "the last detection failed 0 s ago: the toy server's certificate is not trusted "
        "(https://toy.example.com: unable to get local issuer certificate); "
        "the next command tries again"
    )


# ---- a server whose key has no certificate check of its own -------------------------------


class _BareServer(CredentialKey):
    """A server named by its URL alone."""

    url: HttpUrl = Field(description="The bare server's URL.")


class _BareSettings(BaseModel):
    """The bare plugin's settings."""

    server: Annotated[_BareServer | None, NeedsSetup] = Field(
        default=None, description="The bare server."
    )
    server_version: ToyVersion | None = Field(
        default=None, description="The bare server's version, instead of detecting it."
    )


class _BareApi(Protocol):
    def item(self, name: str) -> Item: ...


class _Only(ApiAdapter[_BareSettings, ToyVersion], _BareApi):
    """Toy 3 and later.

    API v2.
    """

    recorded = (ToyVersion.parse("Toy 3.0"),)

    @classmethod
    def serves(cls, version: ToyVersion) -> bool:
        return version.release >= (3,)

    def item(self, name: str) -> Item:
        return Item.model_validate(self.connect().get_json_dict(f"/items/{name}"))


_BARE_TOKEN = Credential(key=_BareServer, env=("BARE_TOKEN",))
_BARE_API = ServerApi[_BareApi, _BareSettings, ToyVersion](
    server=key(_BareSettings).server,
    credential=_BARE_TOKEN,
    detect=detect,
    adapters=(_Only,),
    override=key(_BareSettings).server_version,
)


class _Show(Command[_BareSettings]):
    """Show one item."""

    name: str = Field(description="The item.")
    output: Output[Item]

    def run(self) -> Item:
        return _BARE_API.port(self.settings).item(self.name)


class Bare(Plugin):
    """The bare plugin (a test's)."""

    settings = _BareSettings
    commands = (_Show,)
    token = _BARE_TOKEN
    server_api = _BARE_API


def test_a_server_without_its_own_certificate_check_names_untapeds_bundle_alone(
    install: Installer, transport: Callable[[httpx.HTTPError], list[str]]
) -> None:
    transport(_untrusted())
    settings = _BareSettings.model_validate({"server": {"url": "https://bare.example.com"}})
    bare = install(Bare, settings=settings)

    ran = bare.run(_Show(name="a"))

    assert ran.stderr[-1] == (
        "hint: when a private CA signed it, run `untaped config set "
        "untaped.http.ca_bundle_path <PATH>` with the CA's file"
    )
    row = _server_api_row(bare, "bare")
    assert row["fix"][-4:] == ["config", "set", "untaped.http.ca_bundle_path", "<PATH>"]
