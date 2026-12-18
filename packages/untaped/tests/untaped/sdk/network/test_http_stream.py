"""``HttpClient.stream``, and ``download`` and ``upload`` built on it.

A streamed exchange is signed, redirected, retried and refused as
``request`` is, up to the response: once its body is being read, only the
caller knows whether starting over is safe. ``download`` knows (it starts
its file again), and ``upload`` reads its file again for every attempt.
"""

from __future__ import annotations

import hashlib
import os
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any, ClassVar

import httpx
import pytest
import respx
from pydantic import BaseModel, SecretStr

from untaped.sdk.errors import HttpError, HttpStatusError, HttpTransportError
from untaped.sdk.network.http import Downloaded, HttpClient, RetryPolicy, connected_client
from untaped.sdk.testing import ManualClock

BASE = "https://files.example.com"
BIG = bytes(range(256)) * 1024  # 256 KiB: several chunks


@pytest.fixture(autouse=True)
def slept(clock: ManualClock) -> list[float]:
    """The backoff delays, waited on the test's clock."""
    return clock.slept


class _Broken(httpx.SyncByteStream):
    """A response body that ends in a read error after its first bytes."""

    def __iter__(self) -> Iterator[bytes]:
        yield b"partial"
        raise httpx.ReadError("connection reset")


def _broken() -> httpx.Response:
    return httpx.Response(200, stream=_Broken())


class _Settings(BaseModel):
    """A service with a token."""

    token: SecretStr | None = None


def _client(**kwargs: object) -> HttpClient:
    return HttpClient(base_url=BASE, **kwargs)  # type: ignore[arg-type]


# --- stream --------------------------------------------------------------------


def test_the_body_is_read_by_the_caller_in_chunks() -> None:
    with respx.mock(base_url=BASE) as mock:
        mock.get("/big").mock(return_value=httpx.Response(200, content=BIG))
        with _client() as client, client.stream("GET", "/big") as response:
            assert not response.is_closed
            chunks = list(response.iter_bytes(chunk_size=65536))
    assert len(chunks) > 1
    assert b"".join(chunks) == BIG
    assert response.is_closed


def test_a_failed_status_raises_with_a_bounded_snippet_of_the_body() -> None:
    with respx.mock(base_url=BASE) as mock:
        mock.get("/big").mock(return_value=httpx.Response(404, content=b"x" * 10_000))
        with (
            _client() as client,
            pytest.raises(HttpStatusError) as caught,
            client.stream("GET", "/big"),
        ):
            raise AssertionError("the block ran")
    assert caught.value.status_code == 404
    assert caught.value.body == "x" * 2048
    assert caught.value.details["attempts"] == 1


@pytest.mark.parametrize(
    "first",
    [httpx.ConnectError("dns"), httpx.ReadTimeout("slow"), httpx.Response(503)],
    ids=["connect", "read-timeout", "503"],
)
def test_a_failure_before_the_response_is_retried(first: object, slept: list[float]) -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/big").mock(side_effect=[first, httpx.Response(200, content=b"ok")])
        with _client(retry=RetryPolicy()) as client, client.stream("GET", "/big") as response:
            assert response.read() == b"ok"
    assert route.call_count == 2
    assert len(slept) == 1


def test_a_body_that_breaks_while_read_is_a_transport_error_and_is_not_retried() -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/big").mock(side_effect=[_broken(), httpx.Response(200)])
        with (
            _client(retry=RetryPolicy()) as client,
            pytest.raises(HttpTransportError) as caught,
            client.stream("GET", "/big") as response,
        ):
            list(response.iter_bytes())
    assert route.call_count == 1
    assert caught.value.url == f"{BASE}/big"
    assert response.is_closed


def test_what_the_block_raises_itself_is_left_alone() -> None:
    with respx.mock(base_url=BASE) as mock:
        mock.get("/big").mock(return_value=httpx.Response(200, content=BIG))
        with (
            _client() as client,
            pytest.raises(KeyError),
            client.stream("GET", "/big") as response,
        ):
            raise KeyError("mine")
    assert response.is_closed


def test_the_credential_goes_to_its_origin_only() -> None:
    client = connected_client(_Settings(), section="files", base_url=BASE, bearer="s3cr3t")
    with respx.mock(assert_all_called=False) as mock:
        mine = mock.get(f"{BASE}/a").mock(return_value=httpx.Response(200))
        other = mock.get("https://elsewhere.example.com/a").mock(return_value=httpx.Response(200))
        with client, client.stream("GET", "/a") as response:
            response.read()
        with (
            pytest.raises(HttpError, match="refusing to send files's credential"),
            client.stream("GET", "https://elsewhere.example.com/a"),
        ):
            raise AssertionError("the block ran")
    assert mine.calls.last.request.headers["Authorization"] == "Bearer s3cr3t"
    assert not other.called


def test_a_redirect_is_followed_on_its_origin_and_refused_off_it() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{BASE}/a").mock(return_value=httpx.Response(302, headers={"Location": "/b"}))
        mock.get(f"{BASE}/b").mock(return_value=httpx.Response(200, content=b"moved"))
        mock.get(f"{BASE}/c").mock(
            return_value=httpx.Response(302, headers={"Location": "https://cdn.example.net/c"})
        )
        cdn = mock.get("https://cdn.example.net/c").mock(return_value=httpx.Response(200))
        with _client() as client:
            with client.stream("GET", "/a", follow_redirects=True) as response:
                assert response.read() == b"moved"
            with client.stream("GET", "/a") as response:
                assert response.status_code == 302  # returned, as request returns it
            with (
                pytest.raises(HttpError, match="it leaves the origin"),
                client.stream("GET", "/c", follow_redirects=True),
            ):
                raise AssertionError("the block ran")
    assert not cdn.called


def test_a_body_is_read_again_for_each_attempt(tmp_path: Path) -> None:
    source = tmp_path / "app.tar.gz"
    source.write_bytes(BIG)
    seen: list[tuple[bytes, str | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.read(), request.headers.get("Content-Length")))
        return httpx.Response(503 if len(seen) == 1 else 201)

    with respx.mock(base_url=BASE) as mock:
        mock.put("/app.tar.gz").mock(side_effect=answer)
        with _client(retry=RetryPolicy()) as client:
            with client.stream("PUT", "/app.tar.gz", body=source) as response:
                assert response.status_code == 201
            calls = iter([[b"one", b"two"], [b"one", b"two"]])
            with client.stream("PUT", "/app.tar.gz", body=lambda: next(calls)) as response:
                assert response.status_code == 201
    assert seen[:2] == [(BIG, str(len(BIG)))] * 2
    assert seen[2] == (b"onetwo", None)


def test_a_body_and_content_together_are_refused(tmp_path: Path) -> None:
    with (
        _client() as client,
        pytest.raises(TypeError, match="body="),
        client.stream("PUT", "/a", body=tmp_path / "a", content=b"x"),
    ):
        raise AssertionError("the block ran")


# --- download ------------------------------------------------------------------


def test_download_writes_the_file_and_says_its_size_and_checksum(tmp_path: Path) -> None:
    target = tmp_path / "app.tar.gz"
    with respx.mock(base_url=BASE) as mock:
        mock.get("/app.tar.gz").mock(return_value=httpx.Response(200, content=BIG))
        with _client() as client:
            got = client.download("/app.tar.gz", to=target)
    assert got == Downloaded(path=target, size=len(BIG), sha256=hashlib.sha256(BIG).hexdigest())
    assert target.read_bytes() == BIG
    assert [each.name for each in tmp_path.iterdir()] == ["app.tar.gz"]


def test_download_follows_a_redirect_on_the_origin(tmp_path: Path) -> None:
    with respx.mock(base_url=BASE) as mock:
        mock.get("/latest").mock(return_value=httpx.Response(302, headers={"Location": "/1.2"}))
        mock.get("/1.2").mock(return_value=httpx.Response(200, content=b"v1.2"))
        with _client() as client:
            client.download("/latest", to=tmp_path / "app")
    assert (tmp_path / "app").read_bytes() == b"v1.2"


def test_a_failed_download_leaves_the_target_as_it_was_and_nothing_else(tmp_path: Path) -> None:
    target = tmp_path / "app.tar.gz"
    target.write_bytes(b"old")
    with respx.mock(base_url=BASE) as mock:
        mock.get("/app.tar.gz").mock(return_value=httpx.Response(404))
        with _client() as client, pytest.raises(HttpStatusError):
            client.download("/app.tar.gz", to=target)
    assert target.read_bytes() == b"old"
    assert [each.name for each in tmp_path.iterdir()] == ["app.tar.gz"]


def test_a_transfer_that_breaks_starts_over(tmp_path: Path, slept: list[float]) -> None:
    target = tmp_path / "app.tar.gz"
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app.tar.gz").mock(
            side_effect=[_broken(), httpx.Response(200, content=BIG)]
        )
        with _client(retry=RetryPolicy()) as client:
            got = client.download("/app.tar.gz", to=target)
    assert route.call_count == 2
    assert len(slept) == 1
    assert target.read_bytes() == BIG  # none of the first attempt's bytes
    assert got.sha256 == hashlib.sha256(BIG).hexdigest()


def test_a_transfer_that_keeps_breaking_fails_with_nothing_left(tmp_path: Path) -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app.tar.gz").mock(side_effect=lambda request: _broken())
        with _client(retry=RetryPolicy()) as client, pytest.raises(HttpTransportError) as caught:
            client.download("/app.tar.gz", to=tmp_path / "app.tar.gz")
    assert route.call_count == 3
    assert caught.value.details["attempts"] == 3
    assert list(tmp_path.iterdir()) == []


def test_without_a_retry_policy_a_broken_transfer_is_not_started_over(tmp_path: Path) -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app.tar.gz").mock(side_effect=lambda request: _broken())
        with _client(retry=RetryPolicy()) as client, pytest.raises(HttpTransportError):
            client.download("/app.tar.gz", to=tmp_path / "app.tar.gz", retry=None)
    assert route.call_count == 1


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(204),
        httpx.Response(206, content=b"part", headers={"Content-Range": "bytes 0-3/9"}),
        httpx.Response(304),
        httpx.Response(302, content=b"<html>moved</html>"),  # no Location to follow
    ],
    ids=["204", "206", "304", "302"],
)
def test_an_answer_that_is_not_the_file_is_refused_and_the_target_kept(
    tmp_path: Path, answer: httpx.Response
) -> None:
    target = tmp_path / "app.tar.gz"
    target.write_bytes(b"old")
    with respx.mock(base_url=BASE) as mock:
        mock.get("/app.tar.gz").mock(return_value=answer)
        with _client() as client, pytest.raises(HttpError) as caught:
            client.download("/app.tar.gz", to=target)
    assert f"HTTP {answer.status_code}" in str(caught.value)
    assert target.read_bytes() == b"old"
    assert [each.name for each in tmp_path.iterdir()] == ["app.tar.gz"]


def test_a_policy_that_retries_no_transport_failure_starts_nothing_over(tmp_path: Path) -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app").mock(side_effect=lambda request: _broken())
        policy = RetryPolicy(retry_on_transport=False)
        with _client(retry=policy) as client, pytest.raises(HttpTransportError):
            client.download("/app", to=tmp_path / "app")
    assert route.call_count == 1


class _Garbled(httpx.SyncByteStream):
    """A response body that is not what its ``Content-Encoding`` says."""

    def __iter__(self) -> Iterator[bytes]:
        raise httpx.DecodingError("Error -3 while decompressing data")
        yield b""  # pragma: no cover - a generator


def test_a_body_that_cannot_be_decoded_is_not_fetched_again(
    tmp_path: Path, slept: list[float]
) -> None:
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app").mock(
            side_effect=lambda request: httpx.Response(200, stream=_Garbled())
        )
        with _client(retry=RetryPolicy()) as client, pytest.raises(HttpTransportError):
            client.download("/app", to=tmp_path / "app")
    assert route.call_count == 1
    assert slept == []


def test_refused_answers_and_broken_transfers_share_one_budget(tmp_path: Path) -> None:
    answers = [httpx.Response(503), _broken(), httpx.Response(503), _broken(), _broken()]
    with respx.mock(base_url=BASE) as mock:
        route = mock.get("/app").mock(side_effect=lambda request: answers.pop(0))
        policy = RetryPolicy(max_attempts=3)
        with _client(retry=policy) as client, pytest.raises(HttpError) as caught:
            client.download("/app", to=tmp_path / "app")
    assert route.call_count == 3  # never max_attempts for each restart
    assert caught.value.details["attempts"] == 3
    assert list(tmp_path.iterdir()) == []


def test_download_writes_through_a_link_and_keeps_the_file_s_permissions(tmp_path: Path) -> None:
    real = tmp_path / "store" / "app-1.2"
    real.parent.mkdir()
    real.write_bytes(b"old")
    real.chmod(0o750)
    link = tmp_path / "app"
    link.symlink_to(real)
    with respx.mock(base_url=BASE) as mock:
        mock.get("/app").mock(return_value=httpx.Response(200, content=b"new"))
        with _client() as client:
            client.download("/app", to=link)
    assert link.is_symlink()
    assert real.read_bytes() == b"new"
    assert real.stat().st_mode & 0o777 == 0o750
    assert sorted(each.name for each in tmp_path.iterdir()) == ["app", "store"]


# --- upload --------------------------------------------------------------------


def test_upload_sends_the_file_whole_with_its_length(tmp_path: Path) -> None:
    source = tmp_path / "app.tar.gz"
    source.write_bytes(BIG)
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(201, json={"size": len(request.content)})

    with respx.mock(base_url=BASE) as mock:
        mock.put("/repo/app.tar.gz").mock(side_effect=answer)
        with _client() as client:
            response = client.upload(
                "PUT", "/repo/app.tar.gz", file=source, headers={"X-Checksum": "abc"}
            )
    assert response.json() == {"size": len(BIG)}
    assert seen[0].content == BIG
    assert seen[0].headers["Content-Length"] == str(len(BIG))
    assert "Transfer-Encoding" not in seen[0].headers
    assert seen[0].headers["X-Checksum"] == "abc"


def test_upload_resends_the_whole_file_on_a_retry_and_on_a_redirect(tmp_path: Path) -> None:
    source = tmp_path / "app.tar.gz"
    source.write_bytes(BIG)
    bodies: list[bytes] = []

    def busy_once(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        return httpx.Response(503 if len(bodies) == 1 else 201)

    def stored(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        return httpx.Response(201)

    with respx.mock(base_url=BASE) as mock:
        mock.put("/a").mock(side_effect=busy_once)
        mock.put("/moved").mock(return_value=httpx.Response(307, headers={"Location": "/stored"}))
        mock.put("/stored").mock(side_effect=stored)
        with _client(retry=RetryPolicy()) as client:
            assert client.upload("PUT", "/a", file=source).status_code == 201
            moved = client.upload("PUT", "/moved", file=source, follow_redirects=True)
    assert moved.status_code == 201
    assert bodies == [BIG, BIG, BIG]


def test_a_file_that_is_not_there_fails_before_anything_is_sent(tmp_path: Path) -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        route = mock.put("/a").mock(return_value=httpx.Response(201))
        with _client() as client, pytest.raises(FileNotFoundError):
            client.upload("PUT", "/a", file=tmp_path / "missing")
    assert not route.called


def test_upload_is_sent_again_when_its_answer_breaks_as_a_request_is(tmp_path: Path) -> None:
    source = tmp_path / "app.tar.gz"
    source.write_bytes(BIG)
    answers = [httpx.Response(201, stream=_Broken()), httpx.Response(201, json={"ok": True})]
    with respx.mock(base_url=BASE) as mock:
        route = mock.put("/a").mock(side_effect=lambda request: answers.pop(0))
        with _client(retry=RetryPolicy()) as client:
            response = client.upload("PUT", "/a", file=source)
    assert route.call_count == 2
    assert response.json() == {"ok": True}


class _Misread(type(Path())):  # type: ignore[misc]
    """A file whose size is ``OFF`` bytes away from what ``stat`` said when it is read."""

    OFF = 0

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        real = super().stat(follow_symlinks=follow_symlinks)
        return os.stat_result((*real[:6], real.st_size + self.OFF, *real[7:]))


@pytest.mark.parametrize("off", [5, -5], ids=["shrank", "grew"])
def test_a_file_that_changes_size_while_it_is_sent_is_an_http_error(
    tmp_path: Path, off: int
) -> None:
    source = _Misread(tmp_path / "app.tar.gz")
    source.write_bytes(BIG)
    source.OFF = off
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        route = mock.put("/a").mock(return_value=httpx.Response(201))
        with _client() as client, pytest.raises(HttpError, match="changed size"):
            client.upload("PUT", "/a", file=source)
    assert not route.called  # the request never reached the server whole


class _Watched(type(Path())):  # type: ignore[misc]
    """A file that remembers each handle it was opened with."""

    HANDLES: ClassVar[list[IO[bytes]]] = []

    def open(self, *args: Any, **kwargs: Any) -> Any:
        handle = super().open(*args, **kwargs)
        self.HANDLES.append(handle)
        return handle


def _deaf_server() -> tuple[str, threading.Thread]:
    """A server that answers 413 as soon as the headers arrive and reads no body."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        with listener:
            peer, _ = listener.accept()
            with peer:
                seen = b""
                while b"\r\n\r\n" not in seen:
                    seen += peer.recv(4096)
                peer.sendall(b"HTTP/1.1 413 Too Large\r\nContent-Length: 0\r\n\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}", thread


def test_the_file_is_closed_when_the_server_stops_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    _Watched.HANDLES.clear()
    source = _Watched(tmp_path / "big.bin")
    source.write_bytes(b"\0" * (32 * 1024 * 1024))
    base, server = _deaf_server()
    with HttpClient(base_url=base) as client, pytest.raises(HttpError) as caught:
        client.upload("POST", "/a", file=source)
    server.join(timeout=5)
    assert caught.value is not None  # the error is alive, and the file is closed all the same
    assert _Watched.HANDLES
    assert all(handle.closed for handle in _Watched.HANDLES)
