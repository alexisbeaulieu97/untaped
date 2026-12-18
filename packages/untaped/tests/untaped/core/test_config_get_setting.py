from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from pydantic import BaseModel, SecretStr

from untaped.core.config import GetSetting, SettingsFileRepository
from untaped.runtime.settings import (
    get_settings,
    register_profile_settings,
)
from untaped.sdk._schema import Choices
from untaped.sdk.errors import ConfigError
from untaped.sdk.health.deprecated_keys import Renamed


class DemoPluginSettings(BaseModel):
    base_url: str | None = None
    token: SecretStr | None = None
    default_token: SecretStr = SecretStr("default-secret")


@pytest.fixture(autouse=True)
def _isolate_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The testing plugin resets the registry and settings cache around each test.
    cfg = tmp_path / "config.yml"
    register_profile_settings("demo", DemoPluginSettings)
    monkeypatch.setenv("UNTAPED_HOME", str(cfg.parent))
    return cfg


@pytest.mark.parametrize(
    ("config", "key", "value", "default", "source", "profile"),
    [
        # Profile-scoped fields are only effective under ``profiles.<name>``;
        # the resolved source names the profile that supplied the value.
        (
            "format_version: 2\nuntaped:\n  skills:\n    updates: warn\n",
            "untaped.skills.updates",
            "warn",
            "auto",
            "base",
            "default",
        ),
        (
            "format_version: 2\nuntaped:\n  skills:\n    updates: auto\n"
            "profiles:\n  stage:\n    untaped:\n      skills:\n        updates: warn\n",
            "untaped.skills.updates",
            "warn",
            "auto",
            "profile:stage",
            "stage",
        ),
        (
            "format_version: 2\nuntaped:\n  ui:\n    theme: classic\n",
            "untaped.ui.theme",
            "classic",
            "default",
            "base",
            "default",
        ),
        ("", "untaped.ui.theme", "default", "default", "default", None),
        (
            "format_version: 2\nuntaped:\n  ui:\n    color_roles:\n      error: red\n",
            "untaped.ui.color_roles",
            {"error": "red"},
            {},
            "base",
            "default",
        ),
        (
            "format_version: 2\nuntaped:\n  http:\n    timeout_seconds: 5\n",
            "untaped.http.timeout_seconds",
            5.0,
            30.0,
            "base",
            "default",
        ),
        ("", "untaped.http.timeout_seconds", 30.0, 30.0, "default", None),
    ],
    ids=[
        "default-profile",
        "active-profile",
        "ui",
        "ui-default",
        "ui-mapping",
        "http",
        "http-default",
    ],
)
def test_get_returns_effective_value_default_source_and_profile(
    _isolate_settings: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    key: str,
    value: object,
    default: object,
    source: str,
    profile: str | None,
) -> None:
    _isolate_settings.write_text(config)
    if profile not in (None, "default"):
        monkeypatch.setenv("UNTAPED_PROFILE", profile)

    entry = GetSetting(SettingsFileRepository())(key)

    assert (entry.key, entry.value, entry.default) == (key, value, default)
    assert entry.source.label == source
    assert entry.profile == profile


def test_get_honours_environment_override(
    _isolate_settings: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_settings.write_text("format_version: 2\nuntaped:\n  skills:\n    updates: warn\n")
    monkeypatch.setenv("UNTAPED_UNTAPED__SKILLS__UPDATES", "off")
    get_settings.cache_clear()

    entry = GetSetting(SettingsFileRepository())("untaped.skills.updates")

    assert entry.value == "off"
    assert entry.source.label == "env"
    assert entry.profile is None


@pytest.mark.parametrize(
    ("key", "reveal", "value", "default"),
    [
        ("demo.token", False, "***", None),
        ("demo.token", True, "secret-token", None),
        # A secret *default* follows the same reveal gate.
        ("demo.default_token", False, "***", "***"),
        ("demo.default_token", True, "default-secret", "default-secret"),
    ],
)
def test_get_secrets_follow_the_reveal_gate(
    _isolate_settings: Path, key: str, reveal: bool, value: str, default: str | None
) -> None:
    _isolate_settings.write_text("format_version: 2\ndemo:\n  token: secret-token\n")

    entry = GetSetting(SettingsFileRepository())(key, reveal_secrets=reveal)

    assert entry.value == value
    assert entry.default == default


def test_get_unknown_profile_setting_is_rejected(_isolate_settings: Path) -> None:
    with pytest.raises(ConfigError, match="setting not found"):
        GetSetting(SettingsFileRepository())("plugins.tool.spec")


def test_an_unknown_key_lists_its_sections_keys_or_the_sections(_isolate_settings: Path) -> None:
    get = GetSetting(SettingsFileRepository())
    with pytest.raises(ConfigError) as in_section:
        get("demo.nope")
    assert str(in_section.value) == (
        "setting not found: 'demo.nope'; known: demo.base_url, demo.token, demo.default_token"
    )
    assert in_section.value.category == "not_found"
    with pytest.raises(ConfigError) as no_section:
        get("bogus.key")
    assert "; known: " in str(no_section.value)
    assert "demo" in str(no_section.value).partition("; known: ")[2].split(", ")


class _Server(BaseModel):
    url: str | None = None
    verify_tls: bool = True
    timeout_seconds: float = 30.0


class _Hooks(BaseModel):
    timeout_seconds: float = 5.0


class _Cache(BaseModel):
    ttl: int = 0


class _Caches(BaseModel):
    a: _Cache = _Cache()
    b: _Cache = _Cache()
    c: _Cache = _Cache()
    d: _Cache = _Cache()


class LabSettings(BaseModel):
    server: _Server = _Server()
    hooks: _Hooks = _Hooks()
    page_size: int = 200
    caches: _Caches = _Caches()


@pytest.mark.parametrize(
    ("key", "said"),
    [
        # a slip of the hand beside the key it means
        ("lab.server.urll", "; did you mean 'lab.server.url'? known: lab.server.url, "),
        ("lab.server.verfy_tls", "; did you mean 'lab.server.verify_tls'? known: lab.server.url, "),
        ("lab.servr.url", "; did you mean 'lab.server.url'? known: lab.server.url, "),
        # a key written without what it sits under
        ("lab.url", "; did you mean 'lab.server.url'? known: lab.server.url, "),
        ("server.url", "; did you mean 'lab.server.url'? known: demo, lab, untaped\n"),
        (
            "lab.timeout_seconds",
            "; did you mean 'lab.server.timeout_seconds' or 'lab.hooks.timeout_seconds'? known: ",
        ),
        # a group of keys is answered with the keys under it, not its whole section
        ("lab.server", "; known: lab.server.url, lab.server.verify_tls, lab.server.timeout_"),
        # too many keys end as it does to offer: they are what exists
        ("ttl", "; known: lab.caches.a.ttl, lab.caches.b.ttl, lab.caches.c.ttl, lab.caches.d.t"),
        # nothing near: the section's keys alone
        ("lab.nope", "; known: lab.server.url, "),
    ],
)
def test_an_unknown_key_is_answered_with_the_keys_it_may_mean(key: str, said: str) -> None:
    register_profile_settings("lab", LabSettings)

    with pytest.raises(ConfigError) as refused:
        GetSetting(SettingsFileRepository())(key)

    assert f"{refused.value}\n".startswith(f"setting not found: {key!r}{said}"), str(refused.value)


def test_a_group_lists_only_its_own_keys() -> None:
    register_profile_settings("lab", LabSettings)

    with pytest.raises(ConfigError) as refused:
        GetSetting(SettingsFileRepository())("lab.server")

    assert "lab.page_size" not in str(refused.value)
    assert "did you mean" not in str(refused.value)


_SYMBOLS = (
    "format_version: 2\nuntaped:\n  ui: {theme: plain, symbols: {error: X, bogus: y}}\n"
    "profiles:\n  work:\n    untaped:\n      ui: {symbols: {success: S}}\n"
)


def test_list_names_gives_each_declared_name_its_value_and_source(
    _isolate_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untaped.core.config.use_cases import ListNames
    from untaped.runtime.theme import BUILTIN_THEMES, SYMBOL_NAMES

    _isolate_settings.write_text(_SYMBOLS)
    monkeypatch.setenv("UNTAPED_PROFILE", "work")

    names = {item.name: item for item in ListNames(SettingsFileRepository())("untaped.ui.symbols")}

    assert list(names)[: len(SYMBOL_NAMES)] == list(SYMBOL_NAMES)
    assert (names["success"].value, names["success"].source) == ("S", "profile:work")
    assert (names["error"].value, names["error"].source) == ("X", "base")
    plain = BUILTIN_THEMES["plain"].symbols["warning"]  # the theme the profiles chose
    assert (names["warning"].value, names["warning"].source) == (plain, "theme")
    assert (names["bogus"].source, names["bogus"].declared) == ("base", False)


def test_list_names_says_which_names_a_variable_sets(
    _isolate_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untaped.core.config.use_cases import ListNames

    _isolate_settings.write_text(_SYMBOLS)
    monkeypatch.setenv("UNTAPED_PROFILE", "work")
    monkeypatch.setenv("UNTAPED_UNTAPED__UI__SYMBOLS", '{"info": "i"}')

    names = {item.name: item for item in ListNames(SettingsFileRepository())("untaped.ui.symbols")}

    assert (names["info"].value, names["info"].source) == ("i", "UNTAPED_UNTAPED__UI__SYMBOLS")
    assert names["success"].source == "profile:work"  # the variable is merged over the profiles


def test_list_names_refuses_a_key_that_declares_none() -> None:
    from untaped.core.config.use_cases import ListNames

    with pytest.raises(ConfigError, match="declares no names"):
        ListNames(SettingsFileRepository())("untaped.ui.theme")


def test_list_names_under_a_profile_shows_what_its_own_names_inherit(
    _isolate_settings: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from untaped.core.config.use_cases import ListNames
    from untaped.runtime.theme import BUILTIN_THEMES

    _isolate_settings.write_text(
        "format_version: 2\nuntaped:\n  ui: {symbols: {error: X}}\n"
        "profiles:\n  work:\n    untaped:\n      ui: {symbols: {success: S, error: E}}\n"
    )
    monkeypatch.setenv("UNTAPED_PROFILE", "work")

    names = {
        item.name: item
        for item in ListNames(SettingsFileRepository())("untaped.ui.symbols", under="work")
    }

    assert (names["error"].value, names["error"].source) == ("X", "base")
    theme = BUILTIN_THEMES["default"].symbols["success"]
    assert (names["success"].value, names["success"].source) == (theme, "theme")


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("UNTAPED_UNTAPED__UI__SYMBOLS__SUCCESS", "W"),
        ("UNTAPED_UNTAPED__UI", '{"symbols": {"success": "W"}}'),
    ],
)
def test_list_names_finds_a_variable_at_any_depth(
    _isolate_settings: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    from untaped.core.config.use_cases import ListNames

    _isolate_settings.write_text(_SYMBOLS)
    monkeypatch.setenv("UNTAPED_PROFILE", "work")
    monkeypatch.setenv(variable, value)

    names = {
        item.name: item
        for item in ListNames(SettingsFileRepository())("untaped.ui.symbols", under="work")
    }

    assert (names["success"].value, names["success"].source) == ("W", variable)
    assert names["success"].variable == variable  # it wins over the profile's own ``S``
    assert names["error"].source == "base"


def test_list_names_leaves_a_name_its_defaults_lack_unset(_isolate_settings: Path) -> None:
    from untaped.core.config.use_cases import ListNames

    _isolate_settings.write_text("format_version: 2\n")

    names = {
        item.name: item for item in ListNames(SettingsFileRepository())("untaped.ui.color_roles")
    }

    assert (names["header"].value, names["header"].source) == (None, "theme")
    assert (names["success"].value, names["success"].source) == ("green", "theme")


class MarksPlugin(BaseModel):
    renamed_keys: ClassVar[Mapping[str, object]] = {"old_marks": Renamed("marks", removed_in=12)}

    marks: Annotated[dict[str, str], Choices(lambda: ("a", "b"), "marks")] = {}


@pytest.mark.parametrize(
    ("variable", "value"),
    [("UNTAPED_MARKS__OLD_MARKS__A", "E"), ("UNTAPED_MARKS", '{"old_marks": {"a": "E"}}')],
)
def test_list_names_shows_a_value_an_old_spelling_sets(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    from untaped.core.config.use_cases import ListNames

    register_profile_settings("marks", MarksPlugin)
    monkeypatch.setenv(variable, value)

    names = {item.name: item for item in ListNames(SettingsFileRepository())("marks.marks")}

    assert names["a"].value == "E" and names["a"].variable is not None


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ('{"symbols": {"info": "i"}}', True),
        ('{"symbols": {}}', False),  # the object doesn't hold it
        ('{"symbols": "x"}', True),  # not an object: can't be told apart
        ("nope", True),
    ],
)
def test_env_var_setting_finds_the_deepest_variable_holding_a_leaf(
    monkeypatch: pytest.MonkeyPatch, value: str, found: bool
) -> None:
    from untaped.runtime.settings_env import env_var_setting

    monkeypatch.setenv("UNTAPED_UNTAPED__UI", value)

    assert env_var_setting(("untaped", "ui", "symbols", "info")) == (
        "UNTAPED_UNTAPED__UI" if found else None
    )
