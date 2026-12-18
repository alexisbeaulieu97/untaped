"""Who owns each contract and who fills it, for the current composition.

Owners are the plugins whose classes offer contracts
(:attr:`~untaped.runtime.composed.ComposedPlugin.offers`); providers are the
classes a plugin fills an owner's contracts with
(:meth:`~untaped.runtime.composed.ComposedPlugin.providers`), made once per
process and profile, on the first ask for one of that owner's contracts. A
provider that breaks a rule is quarantined for its own offer only: the
plugin's commands, settings and other offers are untouched. An owner whose
offers can't be read loses its own contracts only; doctor names it.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, cast

from untaped.runtime.config_file import read_config_dict
from untaped.runtime.profile_resolver import selected_profile
from untaped.runtime.registry import CompositionResult
from untaped.runtime.section_models import ExtensionSettings
from untaped.runtime.settings import (
    active_settings_layout,
    load_settings_section,
    registered_profile_model,
)
from untaped.runtime.settings_env import env_var_name
from untaped.sdk._keys import SettingKey
from untaped.sdk.contracts._declare import (
    Binding,
    Contract,
    ContractError,
    ContractInfo,
    NotReady,
    bind,
    bridge_takes,
    contract_of,
    fills,
    item_type,
    old_spellings,
    parameter_problems,
    settings_type,
    unused_methods,
)
from untaped.sdk.contracts._reasons import DoctorReason, QuarantineReason, Reason
from untaped.sdk.errors import ConfigError
from untaped.sdk.network.credentials import is_folder_source
from untaped.sdk.records import kind_of
from untaped.sdk.words import command_line

if TYPE_CHECKING:
    from pydantic import BaseModel

    from untaped.runtime.composed import ComposedPlugin
    from untaped.sdk.storage.cache import Cache

_LOG = logging.getLogger("untaped.contracts")


def upgrade_hint(plugin: str) -> str:
    """The hint for a defect in ``plugin``'s own offer: a newer release may fix it."""
    return f"upgrade untaped-{plugin}"


@dataclass(frozen=True)
class Quarantined:
    """A provider excluded from its owner's contracts, and why."""

    plugin: str
    owner: str
    reason: QuarantineReason
    detail: str
    #: The contract it would fill; ``None`` when its whole group failed to load.
    contract: type[Contract] | None = None
    #: What to do about it; empty: upgrade the plugin, as for any defect in its offer.
    fix: str = ""
    #: The provider class refused; ``None`` when the registry never got to one.
    provider: type[Contract] | None = None
    #: The kind of its own record, when the registry got that far: what it would issue.
    issues: str = ""

    @property
    def described(self) -> str:
        """The detail, then its fix when it names one: what a reader is shown."""
        return f"{self.detail}; {self.fix}" if self.fix else self.detail


@dataclass(frozen=True)
class BoundProvider:
    """A bound provider instance ready to be asked."""

    instance: Contract
    binding: Binding

    @property
    def plugin(self) -> str:
        return self.binding.plugin


@dataclass
class _State:
    composition: CompositionResult
    profile: str
    owners: dict[type[Contract], str] | None = None
    #: Why an owner's ``contracts`` couldn't be read, by plugin.
    broken: dict[str, str] = field(default_factory=dict)
    groups: dict[tuple[str, str], tuple[BoundProvider | Quarantined, ...]] = field(
        default_factory=dict
    )


_STATE: _State | None = None


def _state() -> _State:
    global _STATE
    from untaped.runtime.bootstrap import composition  # noqa: PLC0415 - bootstrap is the CLI's root

    current = composition()
    profile = selected_profile()
    if _STATE is None or _STATE.composition is not current or _STATE.profile != profile:
        _STATE = _State(current, profile)
    return _STATE


def reset() -> None:
    """Forget every loaded provider (tests; a new composition does it by itself)."""
    global _STATE
    _STATE = None


def _plugins(state: _State) -> list[ComposedPlugin]:
    return list(state.composition.plugins)


def _owners(state: _State) -> dict[type[Contract], str]:
    if state.owners is None:
        owners: dict[type[Contract], str] = {}
        for plugin in _plugins(state):
            try:
                declared = _declared(plugin)
            except Exception as exc:
                _LOG.debug(
                    "%s's contracts raised %s", plugin.name, type(exc).__name__, exc_info=exc
                )
                state.broken[plugin.name] = f"{type(exc).__name__}: {exc}"
                continue
            owners.update(dict.fromkeys(declared, plugin.name))
        state.owners = owners
    return state.owners


def _listed(plugin: ComposedPlugin, cache: Cache[Any]) -> bool:
    """Whether ``plugin`` holds a cache under the name ``@cached`` gave ``cache``.

    Its caches are read by id, so its class stays unimported.
    """
    if cache._held_as is not None:
        return True
    return f"{plugin.name}.{cache._declared_as}" in plugin.block_ids("caches")


def _declared(plugin: ComposedPlugin) -> tuple[type[Contract], ...]:
    declared = plugin.offers
    for each in declared:
        info = contract_of(each)
        if info is None or info.cls is not each:
            raise TypeError(f"it lists {each!r}, which is not a Contract declaration")
        for method in info.methods.values():
            cache = method.cache
            # one @cached made is listed under its name (the plugin's declaration lists it)
            if cache is not None and not _listed(plugin, cache):
                raise TypeError(
                    f"{info.cls.__qualname__}.{method.name} is cached in a cache "
                    f"{plugin.name}'s plugin class does not hold"
                )
    return declared


def owner_of(contract: ContractInfo) -> str:
    """The plugin that declares ``contract`` (``ConfigError`` when no installed plugin does)."""
    state = _state()
    owner = _owners(state).get(contract.cls)
    if owner is None:
        unread = "".join(
            f"; {plugin}'s contracts couldn't be read: {why}"
            for plugin, why in state.broken.items()
        )
        raise ConfigError(
            f"no installed plugin declares the contract {contract.cls.__qualname__} "
            f"(list it in its plugin class's offers){unread}"
        )
    return owner


def offers(contract: ContractInfo) -> list[BoundProvider | Quarantined]:
    """Every provider of ``contract`` and every quarantined offer to it, by plugin name."""
    state = _state()
    owner = owner_of(contract)
    found: list[BoundProvider | Quarantined] = []
    for plugin in _plugins(state):
        if owner not in plugin.fill_owners:
            continue
        for entry in _group(state, plugin, owner):
            target = (
                entry.binding.contract.cls if isinstance(entry, BoundProvider) else entry.contract
            )
            if target is None or target is contract.cls:
                found.append(entry)
    return found


def every_offer() -> list[BoundProvider | Quarantined]:
    """Every provider and quarantined offer in the composition (doctor)."""
    state = _state()
    _owners(state)
    found: list[BoundProvider | Quarantined] = []
    for plugin in _plugins(state):
        for owner in plugin.fill_owners:  # each one composed: a fill's owner is a dependency
            if owner not in state.broken:
                found.extend(_group(state, plugin, owner))
    return found


def _group(
    state: _State, plugin: ComposedPlugin, owner: str
) -> tuple[BoundProvider | Quarantined, ...]:
    key = (plugin.name, owner)
    if key not in state.groups:
        state.groups[key] = _load(state, plugin, owner)
    return state.groups[key]


def _load(
    state: _State, plugin: ComposedPlugin, owner: str
) -> tuple[BoundProvider | Quarantined, ...]:
    def whole(reason: QuarantineReason, detail: str) -> tuple[Quarantined, ...]:
        return (Quarantined(plugin.name, owner, reason, detail),)

    try:
        values = plugin.providers(owner)
    except ContractError as exc:
        return whole(_reason(exc.reason), str(exc))
    except Exception as exc:
        _LOG.debug(
            "%s's providers for %s raised %s", plugin.name, owner, type(exc).__name__, exc_info=exc
        )
        detail = f"{type(exc).__name__}: {exc}"
        return whole(Reason.bad_provider, f"{plugin.name}'s providers for {owner} raised {detail}")
    owned = {cls for cls, name in _owners(state).items() if name == owner}
    owner_distribution = next(
        (each.plugin_ref.distribution for each in _plugins(state) if each.name == owner), owner
    )
    entries: list[BoundProvider | Quarantined] = []
    seen: dict[tuple[type[Contract], type[BaseModel] | None], int] = {}
    for value in values:
        entry = _check(
            plugin, owner, owned, value, state.profile, _kinds(state), owner_distribution
        )
        if isinstance(entry, BoundProvider):
            # A plugin fills a contract once per record: providers issuing records of
            # their own (each its own kind) stand side by side; two issuing the same don't.
            contract = entry.binding.contract.cls
            key = (contract, entry.binding.item)
            if key in seen:
                twice = f"{plugin.name} provides {contract.__qualname__} twice"
                if entry.binding.item is not None and not entry.binding.owns_item:
                    twice += f" with the record {entry.binding.item.__qualname__}"
                entries[seen[key]] = _refused(entries[seen[key]], twice)
                entry = _refused(entry, twice)
            else:
                seen[key] = len(entries)
        entries.append(entry)
    return tuple(entries)


def _refused(entry: BoundProvider | Quarantined, detail: str) -> Quarantined:
    """``entry`` refused as a duplicate provider (``bad-provider``) saying ``detail``."""
    if isinstance(entry, Quarantined):
        return replace(entry, reason=Reason.bad_provider, detail=detail, fix="")
    binding = entry.binding
    return Quarantined(
        entry.plugin,
        binding.owner,
        Reason.bad_provider,
        detail,
        binding.contract.cls,
        provider=type(entry.instance),
        issues="" if binding.owns_item else binding.item_kind,
    )


def _kinds(state: _State) -> Callable[[type[BaseModel]], str]:
    """Each model's kind as composition gave it, else as :func:`kind_of` reads it (``""``: none).

    Read from the composition the registry holds, not the run, so a first ask
    from a thread that doesn't see the run binds the same kinds.
    """
    mount = state.composition.mount
    return lambda model: mount.kind_of(model) or kind_of(model) or ""


def _check(
    plugin: ComposedPlugin,
    owner: str,
    owned: set[type[Contract]],
    value: object,
    profile: str,
    kinds: Callable[[type[BaseModel]], str],
    owner_distribution: str,
) -> BoundProvider | Quarantined:
    def quarantined(
        reason: QuarantineReason,
        detail: str,
        contract: type[Contract] | None = None,
        issues: str = "",
    ) -> Quarantined:
        provider = type(value) if isinstance(value, Contract) else None
        return Quarantined(
            plugin.name, owner, reason, detail, contract, provider=provider, issues=issues
        )

    info = contract_of(type(value)) if isinstance(value, Contract) else None
    if info is None or not isinstance(value, Contract) or type(value) is info.cls:
        return quarantined(
            Reason.bad_provider,
            f"{plugin.name} offers {value!r} to {owner}, which is not a provider",
        )
    if info.cls not in owned:
        return quarantined(
            Reason.bad_provider,
            f"{type(value).__qualname__} fills {info.cls.__qualname__}, "
            f"which {owner} does not declare",
        )
    provider = type(value)
    problems = parameter_problems(provider, info)
    if problems:
        detail, fix = _uses_missing(plugin, owner_distribution, problems)
        return Quarantined(plugin.name, owner, Reason.uses_missing, detail, info.cls, fix, provider)
    try:
        item = item_type(provider, info)
        record_kinds = _record_kinds(provider, info, kinds)
    except ContractError as exc:
        return quarantined(_reason(exc.reason), str(exc), info.cls)
    binding = Binding(
        plugin=plugin.name,
        owner=owner,
        contract=info,
        item=item,
        profile=profile,
        item_kind="" if item is None else kinds(item),
        owner_kind="" if info.item is None else kinds(info.item),
        record_kinds=record_kinds,
    )
    if not binding.owns_item and item is not None and not binding.item_kind:
        return quarantined(
            Reason.unresolved_item_type,
            f"{provider.__qualname__}: {item.__qualname__} has no kind, "
            "so a piped record can't find its way back to it",
            info.cls,
        )
    issues = "" if binding.owns_item else binding.item_kind
    if not binding.owns_item:
        missing = [
            name
            for name, method in info.methods.items()
            if method.item_bridge and not fills(provider, info, name)
        ]
        if missing:
            return quarantined(
                Reason.missing_bridge,
                f"{provider.__qualname__} issues {item.__qualname__ if item else '?'} records, "
                f"so it must fill {', '.join(missing)}",
                info.cls,
                issues,
            )
    wanted = settings_type(provider)
    if wanted is not None and wanted is not plugin.settings:
        return quarantined(
            Reason.bad_provider,
            f"{provider.__qualname__} reads Provider[{wanted.__qualname__}], but "
            f"{plugin.name}'s settings model is {plugin.settings.__qualname__}",
            info.cls,
            issues,
        )
    bind(value, binding)
    return BoundProvider(value, binding)


def _record_kinds(
    provider: type[Contract], info: ContractInfo, kinds: Callable[[type[BaseModel]], str]
) -> dict[type, str]:
    """The kinds of what ``provider``'s record bridges take and issue, read now for its threads.

    Raises :class:`ContractError` (``unresolved-item-type``) for a fill that names
    no record with a kind, so a piped one can't find its way back to it.
    """
    found: dict[type, str] = {}
    for name, method in info.methods.items():
        if not method.bridge or method.item_bridge:
            continue
        issued = method.hints["return"]
        found[issued] = kinds(issued)
        if not fills(provider, info, name):
            continue
        takes = bridge_takes(provider, info, name)
        if takes is None or not kinds(takes):
            raise ContractError(
                f"{provider.__qualname__} fills {name} without naming a record of its own "
                "that has a kind: annotate the parameter with one of the plugin's records",
                reason="unresolved-item-type",
            )
        found[takes] = kinds(takes)
    return found


def _uses_missing(
    plugin: ComposedPlugin, owner_distribution: str, problems: list[str]
) -> tuple[str, str]:
    """Why a provider's parameters can't be passed by name, and the fix.

    Usually a parameter of a newer owner than the plugin declares, so
    upgrading the owner fixes it; else the plugin renamed one.
    """
    dist = plugin.plugin_ref.distribution
    newer = f"{dist} may need a newer {owner_distribution} than it declares"
    return f"{'; '.join(problems)}: {newer}", f"upgrade {owner_distribution}, or upgrade {dist}"


def owned_contracts() -> dict[str, list[ContractInfo]]:
    """Every installed owner's readable contracts, by owner, each in declaration order."""
    owned: dict[str, list[ContractInfo]] = {}
    for cls, owner in _owners(_state()).items():
        info = contract_of(cls)
        if info is not None:
            owned.setdefault(owner, []).append(info)
    return owned


def unreadable_owners() -> list[str]:
    """The installed owners whose ``contracts`` function failed, by name."""
    state = _state()
    _owners(state)
    return sorted(state.broken)


def method_providers(contract: ContractInfo, method: str, order: Sequence[str]) -> list[str]:
    """The plugins whose usable providers fill ``contract.method``, as ``gather`` asks them.

    Ranked plugins come first, in ``order``, then the rest by name.
    """
    names = {  # once each: a plugin's providers of one contract share its rank
        entry.plugin
        for entry in offers(contract)
        if isinstance(entry, BoundProvider) and fills(type(entry.instance), contract, method)
    }
    return sorted(
        names, key=lambda name: (name not in order, order.index(name) if name in order else 0, name)
    )


def rankings(owner: str) -> Mapping[str, ExtensionSettings]:
    """``owner``'s ``extensions`` settings in the selected profile, by contract name.

    Only the owner's own section is read, so a broken sibling section never
    blocks an ask; a broken owner section raises its ``ConfigError``.
    """
    if registered_profile_model(owner) is None:
        return {}
    section = load_settings_section(owner)
    extensions: Mapping[str, ExtensionSettings] = getattr(section, "extensions", {})
    return extensions


def ranking(owner: str, contract: str, method: str, old: Sequence[str] = ()) -> tuple[str, ...]:
    """The plugins ranked for ``owner.contract.method``, first first.

    An entry for a contract or method that doesn't exist is never asked for,
    so it changes nothing; doctor reports it (``rank-unknown-method``).
    ``old`` are the method's old spellings (:func:`method_ranking`).
    """
    return method_ranking(rankings(owner).get(contract), method, old)


def method_ranking(
    extension: ExtensionSettings | None, method: str, old: Sequence[str] = ()
) -> tuple[str, ...]:
    """The plugins ``extension`` ranks for ``method``, first first.

    A renamed method with no ranking of its own reads the one kept under its
    first ``old`` spelling that has one, so a ranking set before the rename
    still holds.
    """
    if extension is None:
        return ()
    for name in (method, *old):
        if name in extension.rank:
            return tuple(extension.rank[name])
    return ()


def _contract_name(contract: type[Contract]) -> str:
    info = contract_of(contract)
    return "" if info is None else info.name


@dataclass(frozen=True)
class DoctorRow:
    """One doctor row about contracts: a provider's offer, an owner or a ranking."""

    check: Literal["contract-provider", "contracts", "rank"]
    plugin: str
    status: Literal["pass", "warn"]
    title: DoctorReason
    detail: str
    #: The ``untaped`` command (without the program name) that repairs it.
    fix: str | None = None


def ready_of(provider: BoundProvider, method: str | None = None) -> NotReady | None:
    """``provider``'s ``ready()``, its setting spelled in full; a raising one is not ready.

    With ``method``, a ``NotReady`` naming other ``methods`` doesn't count:
    the provider can answer ``method``. ``key(S).field`` is spelled under the
    section of the plugin whose settings model ``S`` is (the owner rule),
    whoever runs the provider; a model no composed plugin owns is spelled
    under the provider's plugin.
    """
    try:
        ready = provider.instance.ready()
    except Exception as exc:
        _LOG.debug("%s's ready() raised %s", provider.plugin, type(exc).__name__, exc_info=exc)
        return NotReady(f"ready() raised {type(exc).__name__}: {exc}")
    if ready is not None and ready.methods:
        problem = unknown_methods(provider, ready)
        if problem is not None:  # a misspelt or removed method: never ask it on a guess
            return NotReady(problem)
        info = provider.binding.contract
        current = {old: name for name in info.methods for old in old_spellings(info, name)}
        ready = replace(ready, methods=tuple(current.get(name, name) for name in ready.methods))
        if method is not None and method not in ready.methods:
            return None
    if ready is None or ready.setting is None:
        return ready
    spelled = replace(ready)  # ``spelled`` is core's to set, so no provider passes it
    object.__setattr__(spelled, "spelled", f"{_section(provider, ready.setting)}.{ready.setting}")
    return spelled


def unknown_methods(provider: BoundProvider, ready: NotReady) -> str | None:
    """Why ``ready.methods`` can't be read: the names the provider's contract doesn't have.

    A deprecated old spelling of a renamed method is known (``ready_of`` reads
    it as the new name).
    """
    info = provider.binding.contract
    unknown = [name for name in ready.methods if name not in info.methods]
    if not unknown:
        return None
    return f"ready() names methods {info.name} doesn't have: {', '.join(unknown)}"


def _section(provider: BoundProvider, setting: SettingKey) -> str:
    from untaped.sdk._run import run_or_none  # noqa: PLC0415 - the run imports the registry

    run = run_or_none()
    if run is not None:
        try:
            return run.composition.owner_of_settings(SettingKey.model_of(setting))
        except LookupError:
            pass
    return provider.plugin


def _reason(word: str) -> QuarantineReason:
    """A declaration error's reason word as the quarantine reason it is."""
    return cast("QuarantineReason", Reason(word))


def doctor_rows(
    plugins: frozenset[str] | None = None, *, unread: str | None = None
) -> list[DoctorRow]:
    """A row per provider offer, per owner whose contracts can't be read, per bad ranking.

    An inactive provider (not configured, or waiting for an owner that isn't
    installed) is a pass row; a quarantined offer, a method the contract no
    longer has and a ranking naming a missing contract, method or plugin warn.
    ``plugins`` limits the rows to those plugins (a provider's, or an owner's).
    ``unread`` says why the run's settings can't be read (doctor's skipped
    detail); an inactive provider's row then says it in place of its reason.
    """

    def wanted(name: str) -> bool:
        return plugins is None or name in plugins

    rows = [_offer_row(entry, unread) for entry in every_offer() if wanted(entry.plugin)]
    state = _state()
    for plugin, why in state.broken.items():
        if wanted(plugin):
            detail = f"contracts couldn't be read: {why}"
            rows.append(DoctorRow("contracts", plugin, "warn", Reason.bad_contracts, detail))
    known = {each.name for each in _plugins(state)}
    known |= {record.name for record in state.composition.quarantine}
    owners = owned_contracts()
    for each in _plugins(state):
        if each.owns_contracts and each.name not in state.broken and wanted(each.name):
            rows += _rank_rows(each.name, owners.get(each.name, []), known)
    return rows


def _offer_row(entry: BoundProvider | Quarantined, unread: str | None = None) -> DoctorRow:
    upgrade = upgrade_hint(entry.plugin)
    if isinstance(entry, Quarantined):
        name = "" if entry.contract is None else f".{_contract_name(entry.contract)}"
        issues = f" ({entry.issues})" if entry.issues else ""
        detail = f"{entry.owner}{name}{issues}: {entry.detail}; {entry.fix or upgrade}"
        return DoctorRow("contract-provider", entry.plugin, "warn", entry.reason, detail)
    info = entry.binding.contract
    issues = "" if entry.binding.owns_item else entry.binding.item_kind
    what = f"{entry.binding.owner}.{info.name}" + (f" ({issues})" if issues else "")
    provider = type(entry.instance)
    unused = unused_methods(provider, info)
    if unused:
        detail = f"{what}: {', '.join(unused)} (not in {info.name}; never called); {upgrade}"
        return DoctorRow("contract-provider", entry.plugin, "warn", Reason.unused_method, detail)
    ready = ready_of(entry)
    if ready is not None:
        why = f"waits for {ready.spelled}" if ready.spelled else f"inactive: {ready.reason}"
        only = f"{', '.join(ready.methods)} " if ready.methods else ""
        detail = f"{what}: {only}{why}" if unread is None else f"{what}: {unread}"
        return DoctorRow("contract-provider", entry.plugin, "pass", Reason.not_configured, detail)
    methods = ", ".join(name for name in info.methods if fills(provider, info, name))
    detail = f"fills {what}: {methods}"
    return DoctorRow("contract-provider", entry.plugin, "pass", Reason.active, detail)


def _rank_rows(owner: str, contracts: list[ContractInfo], known: set[str]) -> list[DoctorRow]:
    """Rows for rankings doctor can't follow; ``known`` holds installed and quarantined plugins.

    A quarantined plugin stays in its ranking: it works again once upgraded.
    """
    try:
        extensions = rankings(owner)
    except ConfigError:
        return []  # the owner's settings row already fails
    from untaped.core.commands.plugins import Rank  # noqa: PLC0415 - core imports the runtime

    declared = {info.name: info for info in contracts}
    holders = _holders()
    rows: list[DoctorRow] = []
    for contract, extension in extensions.items():
        info = declared.get(contract)
        for method, plugins in extension.rank.items():
            path = (owner, "extensions", contract, "rank", method)
            key = ".".join(path)
            holder = holders(path)
            rank = command_line(Rank.spelled(f"{owner}.{contract}", method))
            clear = rank.removeprefix("untaped ")
            if info is None or method not in info.methods or info.methods[method].bridge:
                missing = (
                    f"declares no contract {contract}"
                    if info is None
                    else f"declares no method {contract}.{method}"
                    if method not in info.methods
                    else f"asks no one for {contract}.{method} (a bridge)"
                )
                detail = f"{key}: {owner} {missing}; the ranking is ignored{holder.where}"
                fix = holder.fix(clear)
                rows.append(
                    DoctorRow("rank", owner, "warn", Reason.rank_unknown_method, detail, fix)
                )
                continue
            absent = [plugin for plugin in plugins if plugin not in known]
            if absent:
                kept = [plugin for plugin in plugins if plugin in known]
                detail = (
                    f"{key} ranks {', '.join(absent)}, which {_is_are(absent)} not installed"
                    f"{holder.where}"
                )
                fix = holder.fix(" ".join([clear, *kept]))
                rows.append(
                    DoctorRow("rank", owner, "warn", Reason.rank_not_installed, detail, fix)
                )
    return rows


@dataclass(frozen=True)
class _Holder:
    """Where a ranking comes from: the profile whose own data holds it, or the environment."""

    profile: str | None
    env: str | None

    @property
    def where(self) -> str:
        if self.env:
            return f" (set by {self.env})"
        if self.profile is not None and is_folder_source(self.profile):
            return f" (set by {self.profile}'s config.yml)"
        return ""

    def fix(self, command: str) -> str | None:
        """``command`` aimed at the holding profile; none for the environment or a project."""
        if self.profile is None or is_folder_source(self.profile):
            return None
        return f"--profile {self.profile} {command}"


def _holders() -> Callable[[tuple[str, ...]], _Holder]:
    try:
        raw = read_config_dict()
    except ConfigError:
        raw = {}
    provenance = active_settings_layout().resolve(raw).provenance

    environ = {name.upper(): value for name, value in os.environ.items()}

    def holder(path: tuple[str, ...]) -> _Holder:
        for depth in range(len(path), 0, -1):
            name = env_var_name(path[:depth])
            if name in environ and _holds(environ[name], path[depth:]):
                return _Holder(None, name)
        return _Holder(provenance.get(path), None)

    return holder


def _holds(value: str, rest: tuple[str, ...]) -> bool:
    """Whether an environment ``value`` sets the setting ``rest`` below its own (JSON)."""
    if not rest:
        return True
    try:
        cursor: object = json.loads(value)
    except ValueError:
        return False
    for part in rest:
        if not isinstance(cursor, dict) or part not in cursor:
            return False
        cursor = cursor[part]
    return True


def _is_are(names: list[str]) -> str:
    return "is" if len(names) == 1 else "are"
