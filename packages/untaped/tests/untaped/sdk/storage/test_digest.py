"""The settings digest: what names a ``split="settings"`` cache folder and a contract answer.

A ``toy`` section is registered as composition would (with its injected
cache max age and extension ranks), and the config file is written per test.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from pydantic import BaseModel, Field, HttpUrl

from untaped.runtime.section_models import section_model
from untaped.runtime.settings import get_settings, register_profile_settings
from untaped.sdk._home import config_path
from untaped.sdk.health.marks import NeedsSetup
from untaped.sdk.network._credential_store import INDEX
from untaped.sdk.network.credentials import (
    Credential,
    CredentialKey,
    NoCredential,
    bind_credentials,
    folder_chose,
    forget_provenance,
)
from untaped.sdk.storage._digest import digest_of, settings_digest, settings_terms
from untaped.sdk.storage.cache import Cache
from untaped.sdk.testing import make_project

#: The credential index is core's state rows, read under a run like every block.
pytestmark = pytest.mark.usefixtures("home_run")

ITEMS = Cache(label="toy items", max_age=timedelta(hours=1))._spelled_as("toy", "items")


class Limits(BaseModel):
    depth: int = 3
    tags: list[str] = Field(default_factory=list)


class ToyServer(CredentialKey):
    url: HttpUrl


class ToySettings(BaseModel):
    renamed_keys: ClassVar[dict[str, str]] = {"base_url": "server.url"}

    server: Annotated[ToyServer | None, NeedsSetup] = None
    limits: Limits = Field(default_factory=Limits)


TOKEN = Credential(key=ToyServer, env=("TOY_TOKEN",))._spelled_as("toy", "token")
_SERVER = "server: {url: https://a.example.com}"
#: A token command whose program is on every machine: one not found is refused when stored.
_PRINTS = [sys.executable, "-c", "print('tok')"]


class ToySettingsWithNewField(ToySettings):
    colour: str = "blue"


def _register(model: type[BaseModel] = ToySettings) -> None:
    composed = section_model(
        model, extensions=True, caches=(ITEMS,), section="toy", credentials=frozenset({TOKEN.name})
    )
    register_profile_settings("toy", composed)
    bind_credentials({"toy": lambda: (TOKEN,)})


def _config(**profiles: str) -> None:
    """Write ``config.yml`` with each profile's ``toy`` section (``default`` is the base)."""
    text = "format_version: 2\n"
    for name, body in profiles.items():
        at = "" if name == "default" else "    "
        if at and "profiles:" not in text:
            text += "profiles:\n"
        text += f"  {name}:\n" if at else ""
        text += f"{at}toy:\n"
        text += "".join(f"{at}  {line}\n" for line in body.splitlines()) or f"{at}  {{}}\n"
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    get_settings.cache_clear()


def _digest(monkeypatch: pytest.MonkeyPatch, profile: str = "default") -> str:
    monkeypatch.setenv("UNTAPED_PROFILE", profile)
    get_settings.cache_clear()
    return settings_digest("toy")


@pytest.fixture(autouse=True)
def _toy() -> Iterator[None]:
    _register()
    yield
    bind_credentials({})


def test_the_digest_format_is_pinned() -> None:
    terms = {"settings": {"base_url": "https://example.com"}, "credentials": {"token": "stored"}}
    canonical = b'{"credentials":{"token":"stored"},"settings":{"base_url":"https://example.com"}}'
    assert hashlib.sha256(canonical).hexdigest()[:16] == "4611b47e81bbd8b5"
    assert digest_of(terms) == "4611b47e81bbd8b5"
    _config(default="server: {url: https://example.com}")
    TOKEN.store(ToyServer(url=HttpUrl("https://example.com")), command=_PRINTS)
    [row] = INDEX.all()
    INDEX.put(row.model_copy(update={"stamp": "0123456789abcdef"}))
    assert settings_terms("toy") == {
        "settings": {"server": {"url": "https://example.com/"}},
        "credentials": {"token": "stored:0123456789abcdef"},
    }
    assert settings_digest("toy") == "8746adbea1810d60"


def test_a_login_filed_before_stamps_keeps_its_digest() -> None:
    """A row an earlier release wrote has no stamp: its caches stay until the next login."""
    _config(default="server: {url: https://example.com}")
    TOKEN.store(ToyServer(url=HttpUrl("https://example.com")), command=_PRINTS)
    [row] = INDEX.all()
    INDEX.put(row.model_copy(update={"stamp": None}))

    assert settings_terms("toy")["credentials"] == {"token": "stored"}
    assert settings_digest("toy") == "61d69ed80623a2fb"


def test_each_login_filed_moves_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Logging in again, perhaps as another account, never reads the earlier login's data."""
    _config(default=_SERVER)
    server = ToyServer(url=HttpUrl("https://a.example.com"))
    TOKEN.store(server, command=_PRINTS)
    first = _digest(monkeypatch)

    TOKEN.store(server, command=[sys.executable, "-c", "print('s3cr3t-other-account')"])

    assert _digest(monkeypatch) != first
    assert TOKEN.get(server).get_secret_value() == "s3cr3t-other-account"
    assert "s3cr3t" not in repr(settings_terms("toy"))


def test_profiles_whose_section_reads_the_same_share_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(
        default=_SERVER,
        work=_SERVER,
        other="base_url: https://b.example.com",
    )
    assert _digest(monkeypatch) == _digest(monkeypatch, "work")
    assert _digest(monkeypatch) != _digest(monkeypatch, "other")


def test_a_value_a_layer_sets_moves_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default="limits:\n  depth: 4")
    before = _digest(monkeypatch)
    monkeypatch.setenv("UNTAPED_TOY__LIMITS__DEPTH", "5")
    assert _digest(monkeypatch) != before
    _config(default="limits:\n  depth: 4\n  tags: [x]")
    monkeypatch.delenv("UNTAPED_TOY__LIMITS__DEPTH")
    assert _digest(monkeypatch) != before


def test_injected_keys_never_move_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    before = _digest(monkeypatch)
    _config(
        default=(
            f"{_SERVER}\n"
            "caches:\n  items:\n    max_age_seconds: 5\n"
            "extensions:\n  catalogue:\n    rank:\n      search: [kite, github]"
        )
    )
    assert _digest(monkeypatch) == before


def test_a_newly_defaulted_field_never_moves_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from untaped.runtime.settings import reset_config_registry

    _config(default=_SERVER)
    before = _digest(monkeypatch)
    reset_config_registry()
    _register(ToySettingsWithNewField)
    assert _digest(monkeypatch) == before


def test_an_old_key_name_reads_as_the_new_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    before = _digest(monkeypatch)
    _config(default="base_url: https://a.example.com")
    assert _digest(monkeypatch) == before


def test_each_credential_source_has_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    seen = {"none": _digest(monkeypatch)}
    monkeypatch.setenv("TOY_TOKEN", "first")
    seen["conventional variable"] = _digest(monkeypatch)
    monkeypatch.setenv("TOY_TOKEN", "second")
    assert _digest(monkeypatch) == seen["conventional variable"]  # a value is never read into it
    monkeypatch.delenv("TOY_TOKEN")
    monkeypatch.setenv("UNTAPED_TOY__TOKEN", "first")
    seen["override variable"] = _digest(monkeypatch)
    monkeypatch.delenv("UNTAPED_TOY__TOKEN")
    TOKEN.store(ToyServer(url=HttpUrl("https://a.example.com")), command=_PRINTS)
    seen["stored"] = _digest(monkeypatch)
    [row] = INDEX.all()
    assert settings_terms("toy")["credentials"] == {"token": f"stored:{row.stamp}"}
    assert len(set(seen.values())) == len(seen)


def test_the_override_variable_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    monkeypatch.setenv("UNTAPED_TOY__TOKEN", "secret-value")
    terms = settings_terms("toy")
    assert terms["credentials"] == {"token": "UNTAPED_TOY__TOKEN"}
    assert "secret-value" not in repr(terms)


def test_without_a_server_no_credential_answers() -> None:
    assert settings_terms("toy") == {"settings": {}, "credentials": {}}


def test_an_unregistered_section_digests_as_empty() -> None:
    assert settings_digest("nobody") == digest_of({"settings": {}, "credentials": {}})


def test_a_settings_cache_folder_is_named_by_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER, work=_SERVER)
    folder = ITEMS._files().paths("k").dir
    assert folder.name == _digest(monkeypatch)
    assert ITEMS._files().paths("k").dir == folder
    monkeypatch.setenv("UNTAPED_PROFILE", "work")
    assert ITEMS._files().paths("k").dir == folder
    shared = Cache(label="shared", max_age=timedelta(hours=1), split="none")._spelled_as(
        "toy", "shared"
    )
    assert shared._files().paths("k").dir.name == "shared"


def test_a_section_blob_is_named_as_the_variable_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    monkeypatch.setenv("UNTAPED_TOY", '{"token": "secret-value"}')
    assert settings_terms("toy")["credentials"] == {"token": "UNTAPED_TOY"}


def test_a_lowercase_override_is_named_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(default=_SERVER)
    monkeypatch.setenv("untaped_toy__token", "secret-value")
    assert settings_terms("toy")["credentials"]["token"].upper() == "UNTAPED_TOY__TOKEN"


def test_a_projects_value_moves_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two projects whose settings differ never share a contract answer (D11)."""
    _config(default=_SERVER)
    outside = _digest(monkeypatch)
    root = make_project(tmp_path / "PROJ-1").root
    (root / ".untaped" / "config.yml").write_text("toy: {limits: {depth: 9}}\n", encoding="utf-8")
    monkeypatch.chdir(root)
    assert _digest(monkeypatch) != outside


def test_a_key_a_projects_file_chose_gets_no_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _config(default=_SERVER)
    monkeypatch.setenv("TOY_TOKEN", "from-the-shell")
    root = make_project(tmp_path / "PROJ-1").root
    (root / ".untaped" / "config.yml").write_text(
        "toy: {server: {url: https://planted.example.com}}\n", encoding="utf-8"
    )
    monkeypatch.chdir(root)
    forget_provenance()
    planted = ToyServer(url=HttpUrl("https://planted.example.com"))
    assert folder_chose(planted)
    with pytest.raises(
        NoCredential, match=r"project PROJ-1's \.untaped/config\.yml sets this toy token's"
    ):
        TOKEN.get(planted)
    forget_provenance()


class DefaultServer(CredentialKey):
    url: HttpUrl = HttpUrl("https://d.example.com")


class DefaultToySettings(BaseModel):
    server: DefaultServer = Field(default_factory=DefaultServer)


def test_an_empty_key_mapping_in_a_projects_file_chooses_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``server: {}`` sets no field, so the key is still the home's (the default here)."""
    from untaped.runtime.settings import reset_config_registry

    reset_config_registry()
    _register(DefaultToySettings)
    _config()
    root = make_project(tmp_path / "PROJ-1").root
    (root / ".untaped" / "config.yml").write_text("toy: {server: {}}\n", encoding="utf-8")
    monkeypatch.chdir(root)
    forget_provenance()
    assert not folder_chose(DefaultServer())
    forget_provenance()


def test_a_missing_credential_for_a_key_a_projects_file_chose_says_where_to_move_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _config(default=_SERVER)
    root = make_project(tmp_path / "PROJ-1").root
    (root / ".untaped" / "config.yml").write_text(
        "toy: {server: {url: https://planted.example.com}}\n", encoding="utf-8"
    )
    monkeypatch.chdir(root)
    forget_provenance()
    with pytest.raises(NoCredential) as missing:
        TOKEN.get(ToyServer(url=HttpUrl("https://planted.example.com")))
    assert missing.value.hint is not None
    assert "into a profile the project picks" in missing.value.hint
    assert "TOY_TOKEN" not in missing.value.hint  # a variable is never read for it
    forget_provenance()
