"""Versioned, explicitly allowlisted extension contract for trusted HQ plugins."""

import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import KW_ONLY, asdict, dataclass, replace
from enum import StrEnum
from importlib import import_module
from typing import TYPE_CHECKING, Annotated, Any, Literal, NotRequired, TypedDict, get_args

from django.core.exceptions import ImproperlyConfigured
from django.utils.text import Truncator

from hq.platform.application.routes import reverse
lazy from hq.platform.core.models import ServerError, exception_class

from .answer_clock import unstored
from .card_items import Counted
from .composed_providers import DERIVED_PROVIDERS, derived_calendars, provided, provided_under
from .derivations import forget
from .describe import Describe
from .labels import Listed
from .lists import split_list
from .non_empty import RequiredText, holds_something
from .quoted import Quoted
from .tone import Phrase, Tone, words_and_tone
from .ui import DomainOverview, ended
lazy from . import switched_on
lazy from .action_links import open_link, read_link
lazy from .dashboard import readable_notifications
lazy from .findings import model as finding_model, steps as finding_steps
lazy from .findings.derived import finding_key
lazy from .findings.fold import one_per_cause
lazy from .findings.told import Told
lazy from .host_sections import HOST_DOMAINS
lazy from .notifications import item_key
lazy from .plugin_admission import enforce_plugin_admission
lazy from .records.declaration import Records
lazy from .references import Kind
lazy from .section_declarations import NAVIGATION_GROUPS, DomainDescriptor
lazy from .security import Capability, Principal, declared_capabilities, web_principal
lazy from .switched_on import SwitchedOn
lazy from .tables import Fact

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser

    from .action_links import ActionLink
    from .findings.model import Finding, FindingRule
    from .freshness import ReadCadence
    from .topology_model import TopologyRecord

logger = logging.getLogger("severino.composition")

PLUGIN_API_VERSION = 61

PLUGIN_ID = re.compile(r"^[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_]*)+$")
PLUGIN_DISTRIBUTION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLUGIN_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CAPABILITY_NAME = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")
PYTHON_PATH = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
PYTHON_REFERENCE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")
URL_PREFIX = re.compile(r"^(?:[A-Za-z0-9_-]+/)+$")


Check = tuple[str, Callable[[Any, Any], bool], str]


class DeclarationRefused(ImproperlyConfigured):
    """Every field one declaration gets wrong, each with what is wrong there."""

    def __init__(self, subject: str, violations: list[tuple[str, str]]) -> None:
        self.violations = tuple(violations)
        lines = "".join(f"\n  {field}: {message}" for field, message in self.violations)
        super().__init__(f"{subject} is refused, field by field:{lines}")


def _violations(declaration: object, checks: tuple[Check, ...]) -> list[tuple[str, str]]:
    """Every check ``declaration`` fails, each ``(field, holds, message)``:
    ``holds`` is given the field's value and the whole declaration, and
    ``message`` is formatted with the value. A field's type is mypy's to hold."""

    return [
        (name, message.format(value=getattr(declaration, name)))
        for name, holds, message in checks
        if not holds(getattr(declaration, name), declaration)
    ]


def _matches(pattern: re.Pattern[str]) -> Callable[[str, Any], bool]:
    return lambda value, _: pattern.fullmatch(value) is not None


def _each_matches(pattern: re.Pattern[str]) -> Callable[[tuple[str, ...], Any], bool]:
    return lambda values, _: all(pattern.fullmatch(value) for value in values)


def _filled(value: str, _: Any) -> bool:
    return bool(value.strip())


def _distinct(values: tuple[str, ...], _: Any) -> bool:
    return len(values) == len(set(values))


@dataclass(frozen=True, slots=True)
class NavigationItem:
    """A page's place in the menu, which calls it what the page calls itself (``domains.page_name``)."""

    route: str
    order: int = 500
    # Empty renders inline in the primary nav; a name collects this item into
    # the matching dropdown. Defaults to inline so a surface stays reachable in
    # one click, and so existing manifests keep their current placement.
    group: str = ""
    _: KW_ONLY

    def __post_init__(self) -> None:
        if violations := _violations(self, NAVIGATION_CHECKS):
            raise DeclarationRefused(f"Navigation item {self.route!r}", violations)


NAVIGATION_CHECKS: tuple[Check, ...] = (("route", _filled, "is blank"),)


@dataclass(frozen=True, slots=True)
class NavigationGroup:
    """A nav group an extension adds, and what it is for.

    ``name`` is the ``group`` its items give; ``description`` is the sentence a
    reader of the machine contract reads under the group's name, as the host's
    own groups say theirs (``section_declarations.NAVIGATION_GROUPS``).
    """

    name: RequiredText
    description: RequiredText
    _: KW_ONLY

    def __post_init__(self) -> None:
        holds_something(self)


class DashboardPlace(StrEnum):
    """Where a domain's section sits on the dashboard: in the top row, or at
    the foot of the page above its links, for figures that move too rarely to
    lead it."""

    TOP = "top"
    BOTTOM = "bottom"


@dataclass(frozen=True, slots=True)
class PluginIntegration:
    """One extension's complete, lazy executable contribution to HQ."""

    _: KW_ONLY
    capabilities: Callable[[], Iterable[Any]] | None = None
    resources: Callable[[], Iterable[Any]] | None = None
    connections: Callable[[], Iterable[Any]] | None = None
    dashboard: Callable[[], Iterable[dict[str, Any]]] | None = None
    dashboard_place: DashboardPlace = DashboardPlace.TOP
    overview: Callable[[], DomainOverview] | None = None
    # The finding rules the domain raises, as the host's own are declared
    # (``findings.rules``): their findings reach every door that reads
    # findings, Notifications among them, raised under this domain.
    findings: Callable[[], Iterable[FindingRule]] | None = None
    search: Callable[[], Iterable[Any]] | None = None
    # Calendar sources: each a ``CalendarSource`` naming what the domain
    # already knows the date of.
    calendars: Callable[[], Iterable[Any]] | None = None
    # Work that reaches outside the process: each an ``OutboundWork``. HQ
    # derives its job, capability, route, control and audit entries.
    outbound: Callable[[], Iterable[Any]] | None = None
    # How old a reading of each of the extension's kinds may get, by kind:
    # ``hq_sdk.reads.freshness`` and the Connections page judge it by this.
    # Each kind's is asked only as that kind is judged, so it may follow a
    # setting without the host reading it for any other kind.
    cadences: Callable[[], Mapping[str, Callable[[], ReadCadence]]] | None = None
    # The extension's demo records, written for the user it is given into a
    # database the example estate was just written to, by the showcase and
    # standard data sets alone (``hq.platform.core.seeds``). Its dates sit
    # relative to today and its keys are fixed, so every database it writes
    # holds the same pages.
    demo_seed: Callable[[Any], object] | None = None
    # A record's page of each kind ``demo_seed`` writes, by address, which the
    # layout gate and dev:look's ``all`` read beside the host's own.
    demo_pages: Callable[[], Iterable[str]] | None = None
    # Workflows that cross outside systems: each a ``SequenceSpec`` whose
    # steps every surface draws and reads (``application.sequences``).
    sequences: Callable[[], Iterable[Any]] | None = None


@dataclass(frozen=True, slots=True)
class PluginManifest:
    """Who an extension is and what it mounts, checked whole where it is built.

    The extension's import builds it, so one ``DeclarationRefused`` there names
    every field ``MANIFEST_CHECKS`` refuses. What needs the running host (its
    own capabilities, the rest of the installed set) is checked at boot, in
    ``_admitted``.
    """

    id: str
    name: str
    version: str
    distribution: str
    source_repository: str
    api_version: int
    integration_provider: str
    _: KW_ONLY
    django_apps: tuple[str, ...] = ()
    url_prefix: str = ""
    urlconf: str = ""
    navigation: tuple[NavigationItem, ...] = ()
    operator_capabilities: tuple[str, ...] = ()
    mcp_read_capabilities: tuple[str, ...] = ()
    # What the domain holds, in a sentence a reader of HQ's machine contract
    # reads under its name, as a host section's ``DomainDescriptor.description``.
    description: str = ""
    # What each nav group this manifest's items add is for.
    navigation_groups: tuple[NavigationGroup, ...] = ()

    def __post_init__(self) -> None:
        if violations := _violations(self, MANIFEST_CHECKS):
            raise DeclarationRefused(f"Plugin {self.id!r}", violations)


def _held_by_its_operator(granted: tuple[str, ...], manifest: PluginManifest) -> bool:
    return set(granted) <= set(manifest.operator_capabilities)


MANIFEST_CHECKS: tuple[Check, ...] = (
    ("id", _matches(PLUGIN_ID), "is not a plugin id such as example.notes"),
    ("name", _filled, "is blank"),
    ("version", _filled, "is blank"),
    ("distribution", _matches(PLUGIN_DISTRIBUTION), "is not a distribution name: {value!r}"),
    ("source_repository", _matches(PLUGIN_REPOSITORY), "is not an owner/name repository: {value!r}"),
    (
        "api_version",
        lambda version, _: version == PLUGIN_API_VERSION,
        f"requires API {{value}}; HQ supports {PLUGIN_API_VERSION}",
    ),
    ("integration_provider", _matches(PYTHON_REFERENCE), "is not a module:attribute reference: {value!r}"),
    ("django_apps", _each_matches(PYTHON_PATH), "names an app that is not a module path: {value!r}"),
    (
        "url_prefix",
        lambda prefix, _: not prefix or URL_PREFIX.fullmatch(prefix) is not None,
        "is not a relative path ending in /: {value!r}",
    ),
    (
        "urlconf",
        lambda urlconf, _: not urlconf or PYTHON_PATH.fullmatch(urlconf) is not None,
        "is not a module path: {value!r}",
    ),
    (
        "urlconf",
        lambda urlconf, manifest: bool(urlconf) == bool(manifest.url_prefix),
        "is set with url_prefix, or neither is",
    ),
    (
        "navigation_groups",
        lambda groups, manifest: {group.name for group in groups} <= {item.group for item in manifest.navigation},
        "says what a group is for that none of its navigation items is in",
    ),
    (
        "navigation_groups",
        lambda groups, _: _distinct(tuple(group.name for group in groups), _),
        "says what one group is for twice",
    ),
    *(
        check
        for name in ("operator_capabilities", "mcp_read_capabilities")
        for check in (
            (name, _each_matches(CAPABILITY_NAME), "names one that is not a dotted lowercase name: {value!r}"),
            (name, _distinct, "repeats one: {value!r}"),
        )
    ),
    ("mcp_read_capabilities", _held_by_its_operator, "grants MCP what its operator does not hold: {value!r}"),
)


def import_reference(spec: str) -> Any:
    module_name, separator, attribute = spec.partition(":")
    if not separator or not module_name or not attribute:
        raise ImproperlyConfigured(f"Plugin reference {spec!r} must use 'module:attribute'.")
    try:
        return getattr(import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise ImproperlyConfigured(f"Cannot load HQ plugin reference {spec!r}.") from exc


def _load_manifest(reference: str) -> PluginManifest:
    manifest = import_reference(reference)
    if not isinstance(manifest, PluginManifest):
        raise ImproperlyConfigured(f"{reference!r} did not expose PluginManifest.")
    return manifest


def _references() -> tuple[str, ...]:
    raw = os.environ.get("SEVERINO_HQ_PLUGINS", "")
    return tuple(split_list(raw))


def _claims_no_host_capability(manifest: PluginManifest) -> None:
    """A plugin grants only capabilities of its own, which needs the host's to tell."""

    declared = {*manifest.operator_capabilities, *manifest.mcp_read_capabilities}
    claimed = sorted(declared & {str(capability) for capability in declared_capabilities()})
    if claimed:
        raise ImproperlyConfigured(
            f"Plugin {manifest.id!r} declares the host capability "
            f"{', '.join(claimed)}. A plugin grants only capabilities of its own."
        )


def _validate_composition(plugins: tuple[PluginManifest, ...]) -> None:
    """Reject collisions Django would otherwise resolve by ordering."""

    for label, values in (
        ("distribution", [plugin.distribution for plugin in plugins]),
        ("Django app", [app for plugin in plugins for app in plugin.django_apps]),
        # A group says what it is for once: the host's, or one extension's.
        (
            "navigation group",
            [*NAVIGATION_GROUPS, *(group.name for plugin in plugins for group in plugin.navigation_groups)],
        ),
        (
            "URL prefix",
            [plugin.url_prefix for plugin in plugins if plugin.url_prefix],
        ),
    ):
        duplicates = sorted({value for value in values if values.count(value) > 1})
        if duplicates:
            raise ImproperlyConfigured(f"Duplicate plugin {label}: {', '.join(duplicates)}.")

    prefixes = sorted(plugin.url_prefix for plugin in plugins if plugin.url_prefix)
    for index, prefix in enumerate(prefixes):
        nested = next(
            (candidate for candidate in prefixes[index + 1 :] if candidate.startswith(prefix)),
            None,
        )
        if nested:
            raise ImproperlyConfigured(f"Plugin URL prefixes overlap: {prefix!r} and {nested!r}.")


def _admitted() -> tuple[PluginManifest, ...]:
    plugins = []
    ids = set()
    for reference in _references():
        manifest = _load_manifest(reference)
        _claims_no_host_capability(manifest)
        if manifest.id in ids:
            raise ImproperlyConfigured(f"Duplicate HQ plugin id {manifest.id!r}.")
        ids.add(manifest.id)
        plugins.append(manifest)
    installed = tuple(sorted(plugins, key=lambda item: item.id))
    _validate_composition(installed)

    enforce_plugin_admission(installed)
    return installed


def _named(reference: str) -> tuple[object, object]:
    """The module ``reference`` names and its attribute, None before it is imported."""

    name, _, attribute = reference.partition(":")
    module = sys.modules.get(name)
    return module, getattr(module, attribute, None)


def _read_from() -> tuple[object, ...]:
    """What the admitted set is read from: its references, and each module and
    object they name, a manifest's integration provider included."""

    references = _references()
    named = tuple(_named(reference) for reference in references)
    providers = (manifest.integration_provider for _, manifest in named if isinstance(manifest, PluginManifest))
    return (references, *named, *map(_named, providers))


@dataclass(frozen=True, eq=False)
class Composition:
    """What HQ is made of now, the host's enabled sections and its enabled
    extensions, and what each was read from: what is derived from the set is
    cached by it, so a change of its inputs is a new key, never a stale answer."""

    read_from: tuple[object, ...]
    plugins: tuple[PluginManifest, ...]
    # The menu groups that are on, and the host's sections there with them.
    on: SwitchedOn
    sections: tuple[DomainDescriptor, ...]
    # The ones that are not, whose records and declarations stay.
    off: tuple[DomainDescriptor, ...]
    # The record resources of the sections that are off, which a field may still name.
    absent: frozenset[str]
    absent_models: frozenset[str]

    @property
    def stands(self) -> bool:
        """Whether it is still what its inputs say."""

        return self.on == switched_on.held() and self.read_from == _read_from()


_COMPOSED: list[Composition] = []
# Held while the set is admitted, so threads asking at once compose it once.
_COMPOSING = threading.Lock()


def _label(model: str) -> str:
    """A record's ``module:Model`` as Django labels it, ``app.model``."""

    module, _, name = model.partition(":")
    return f"{module.split('.')[-2]}.{name}".lower()


def composition() -> Composition:
    """The composition as its inputs stand now, admitted again once one changes."""

    if _COMPOSED and _COMPOSED[0].stands:
        return _COMPOSED[0]
    with _COMPOSING:
        if _COMPOSED and _COMPOSED[0].stands:
            return _COMPOSED[0]
        changed = bool(_COMPOSED)
        # A section enabled or disabled admits no extension again.
        admitted = changed and _COMPOSED[0].read_from == _read_from()
        plugins = _COMPOSED[0].plugins if admitted else _admitted()
        on = switched_on.held()
        sections = tuple(each for each in HOST_DOMAINS if not each.switch or on is None or each.switch in on)
        off = tuple(each for each in HOST_DOMAINS if each not in sections)
        records = [each.records for each in off if each.records]
        absent = frozenset(each.resource for each in records)
        # Told by name: naming one loads no model, and the settings compose HQ before any may load.
        models = frozenset(_label(each.model) for each in records)
        # Read after admitting, which imports what the references name.
        _COMPOSED[:] = [Composition(_read_from(), plugins, on, sections, off, absent, models)]
        # A question asked of the composition that was is not asked of this one.
        if changed:
            forget()
        return _COMPOSED[0]


def declared_records() -> tuple[Records, ...]:
    """Every host section's records, a disabled one's too: what a record is
    and is held to is read as modules load, whatever is enabled then."""

    return tuple(each.records for each in HOST_DOMAINS if each.records)


def records_of(resource: str) -> Records:
    """The record declaration for one resource; a typo fails at first use."""

    for records in declared_records():
        if records.resource == resource:
            return records
    raise LookupError(f"No host domain declares records for {resource!r}.")


def installed_plugins() -> tuple[PluginManifest, ...]:
    """The admitted manifest set for this process's composition."""

    return composition().plugins


def installed_plugin_apps() -> list[str]:
    return [app for plugin in installed_plugins() for app in plugin.django_apps]


def installed_integrations() -> tuple[tuple[PluginManifest, PluginIntegration], ...]:
    """Pair installed identity with its typed, query-lazy contribution."""

    integrations = []
    for plugin in installed_plugins():
        provider: Callable[[], PluginIntegration] = import_reference(plugin.integration_provider)
        integration = provider()
        if not isinstance(integration, PluginIntegration):
            raise ImproperlyConfigured(f"Plugin {plugin.id!r} integration provider must return PluginIntegration.")
        integrations.append((plugin, _derived(plugin.id, integration)))
    return tuple(integrations)


def _derived(plugin_id: str, integration: PluginIntegration) -> PluginIntegration:
    """``integration`` with each provider of a shared composition derived."""

    derived: dict[str, Any] = {
        field: provided(f"{provided_under(plugin_id)}.{field}", provider)
        for field in DERIVED_PROVIDERS
        if (provider := getattr(integration, field)) is not None
    }
    if integration.calendars is not None:
        derived["calendars"] = derived_calendars(plugin_id, integration.calendars)
    return replace(integration, **derived)


def _provided(attribute: str) -> tuple[Any, ...]:
    return tuple(
        value
        for _, integration in installed_integrations()
        if (provider := getattr(integration, attribute)) is not None
        for value in provider()
    )


def read_source[T](source_id: str, ask: Callable[[], T], unreadable: Callable[[ServerError], T]) -> T:
    """What one source of a composed surface answers, or ``unreadable(error)`` in its place when asking raises.

    Every page, list and snapshot composes many sources, and one that fails
    must not take the rest down with it. The stand-in holds for no time, so no
    derivation that composed it is stored and the next ask tries the source
    again. It is handed the failure as the request keeps it on Errors
    (``server_errors``), unsaved where it keeps none.
    """

    try:
        return ask()
    except Exception as exc:  # whatever one source raises is that source's failure alone
        logger.exception("%s could not be read.", source_id, extra={"event": "composition.source.unreadable"})
        unstored()
        return unreadable(ServerError.kept(exc))


# What a source that could not be read is raised under, keyed by the source.
UNREADABLE = "unreadable"


def said(error: ServerError) -> Quoted:
    """What a source raised, as its stand-in says it: cut short, since its page says the rest."""

    return Quoted(Truncator(error.said).chars(160))


def _where_it_leads(finding: Finding, _node: TopologyRecord | None) -> ActionLink | None:
    return finding.primary


def unreadable_notification(
    source_id: str, label: str, error: ServerError, read_capabilities: tuple[str, ...] = ()
) -> tuple[Finding, ...]:
    """The item a source's notifications stand as when asking raised
    ``error``, opening the error's page on Errors where it has an address.

    It is told to a reader of the source (``read_capabilities``) who may also
    read what Errors keeps, since it says the error's own words.
    """

    page = open_link(exception_class(error.exception), error.get_absolute_url() if error.error_id else "")
    return (
        finding_model.Finding(
            rule=UNREADABLE,
            subject=Kind.SECTION.of(source_id),
            subject_link=read_link("subject", label, ""),
            crossed=finding_model.Level(Tone.ATTENTION),
            claim=said(error),
            primary=page[0] if page else None,
            remedy=finding_steps.Outside(
                finding_steps.Do("Read its traceback.", label=page[0].label),
                _where_it_leads,
            )
            if page
            else None,
            read_capabilities=(*read_capabilities, Capability.READ_AUDIT_LOG),
        ),
    )


def source_notifications(
    source_id: str, label: str, provider: Callable[[], Iterable[Any]], read_capabilities: tuple[str, ...] = ()
) -> tuple[Any, ...]:
    """A source's notifications, or ``unreadable_notification`` for what it raised."""

    return read_source(
        source_id,
        lambda: shown_notifications(source_id, tuple(provider())),
        lambda error: unreadable_notification(source_id, label, error, read_capabilities),
    )


def source_cards(
    source_id: str,
    label: str,
    url: str,
    provider: Callable[[], Iterable[dict[str, Any]]],
    reader: Principal | None = None,
) -> tuple[DashboardCard, ...]:
    """A source's dashboard cards, or one card saying it could not be read:
    what it raised, to a ``reader`` who may read what Errors keeps."""

    return read_source(
        source_id,
        lambda: checked_cards(source_id, tuple(provider())),
        lambda error: (
            {
                "id": f"{source_id}.unreadable",
                "label": label,
                "value": Phrase("Unreadable", Tone.ATTENTION),
                "url": url,
                "detail": said(error) if reader and reader.permits(Capability.READ_AUDIT_LOG) else "Could not be read",
            },
        ),
    )


def source_overview(source_id: str, provider: Callable[[], Any]) -> DomainOverview | None:
    """A source's overview; None for none, or for one that could not be read,
    whose section its cards then fill."""

    return read_source(source_id, lambda: checked_overview(source_id, provider()), lambda _: None)


def judged_notifications(source_id: str, items: tuple[Any, ...]) -> tuple[tuple[Finding, ...], tuple[str, ...]]:
    """A source's items Notifications may show, and why each other one is refused.

    An item is a ``Finding`` that is never a problem alone (a step or
    remedy, the page the work is done on, the reason HQ cannot help, or a
    held request's decision), one per notification key (``notifications.item_key``),
    the worst of each, since a key is what Notifications knows an item by. A
    refusal is the source's defect: its own suite raises it
    (``SOURCE_CHECKS``), and a page keeps the source's other items and logs it
    (``shown_notifications``).
    """

    refused: list[str] = []
    worst: dict[str, Finding] = {}
    for item in items:
        if not isinstance(item, finding_model.Finding):
            refused.append(f"{source_id!r} produced a notification that is not a Finding: {item!r}.")
            continue
        if item.asks and not (item.steps or item.primary or item.remedy or item.held):
            refused.append(f"{source_id!r} produced a notification with no help: {item.said!r}.")
            continue
        key = item_key(source_id, finding_key(item))
        held = worst.get(key)
        if held is not None:
            refused.append(ended(f"{source_id!r} produced two notifications with one key: {key}"))
        if held is None or _urgency(item) < _urgency(held):
            worst[key] = item
    kept = {id(item) for item in worst.values()}
    return tuple(item for item in items if id(item) in kept), tuple(dict.fromkeys(refused))


def shown_notifications(source_id: str, items: tuple[Any, ...]) -> tuple[Finding, ...]:
    """A source's items as a page shows them: one refused item never hides the rest."""

    shown, refused = judged_notifications(source_id, items)
    if refused:
        logger.error(" ".join(refused), extra={"event": "composition.source.refused_item"})
    return shown


def _urgency(item: Finding) -> tuple[int, bool]:
    return item.severity.rank, item.notice is not None


def _refused_notifications(source_id: str, items: tuple[Any, ...]) -> tuple[Finding, ...]:
    """What a source's own suite holds it to: every item shown (``judged_notifications``)."""

    shown, refused = judged_notifications(source_id, items)
    if refused:
        raise ImproperlyConfigured(" ".join(refused))
    return shown


def checked_cards(source_id: str, cards: tuple[Any, ...]) -> tuple[DashboardCard, ...]:
    """``cards`` held to the card contract, each count said in its words: its
    label agreeing with its value, as every surface and transport reads it."""

    _validate_dashboard_cards(cards)
    ids = [card["id"] for card in cards]
    if len(ids) != len(set(ids)):
        raise ImproperlyConfigured(f"{source_id!r} produced two dashboard cards with one id.")
    return tuple(
        card | {"label": card["label"].words, "value": card["label"].count}
        if isinstance(card["label"], Counted)
        else card
        for card in cards
    )


def card_figures(cards: Iterable[Mapping[str, Any]]) -> tuple[Fact, ...]:
    """Checked dashboard cards as the figures a band draws."""

    return tuple(Fact(card["label"], card["value"], card.get("detail", ""), card["url"]) for card in cards)


def card_tone(card: Mapping[str, Any]) -> str:
    """The tone a card's words carry: its value's, else its line's, as a reader of its data reads it."""

    return next((tone for said in (card.get("value"), card.get("detail")) if (tone := _tone_of_words(said))), "")


def _tone_of_words(said: object) -> str:
    if isinstance(said, Listed):
        return next((tone for part in said if (tone := _tone_of_words(part))), "")
    return words_and_tone(said)[1] if isinstance(said, str) else ""


def carried(card: DashboardCard) -> DashboardCard:
    """A card as a transport carries it: a run under its figure (a ``Listed``)
    as its text, which the dashboard draws part by part."""

    return {**card, "detail": str(card["detail"])} if "detail" in card else card


def checked_overview(source_id: str, overview: Any) -> DomainOverview | None:
    if overview is not None and not isinstance(overview, DomainOverview):
        raise ImproperlyConfigured(f"{source_id!r} overview must return DomainOverview.")
    return overview


SOURCE_CHECKS: dict[str, Callable[[str, Any], Any]] = {
    "findings": lambda source_id, answer: _refused_notifications(source_id, tuple(answer)),
    "dashboard": lambda source_id, answer: checked_cards(source_id, tuple(answer)),
    "overview": checked_overview,
}


# A card is a scalar and a link, plus optional interpretation. Kept deliberately
# small: the aggregate is rendered by surfaces that compose many extensions at
# once, so a card must be cheap to produce and safe to show beside any other.
# A card that counts things gives a ``Counted`` as its label and no value, so a
# line that sets the label after the count says "1 Draft", never "1 Drafts".
# Its value and its detail carry their tone in their words, a ``Phrase``.
type CardTrend = Literal["up", "down", "flat"]


class DashboardCard(TypedDict):
    """A headline reading on the dashboard, and the page it links to."""

    id: Annotated[str, Describe("The card's id, unique on the dashboard.")]
    label: Annotated[str, Describe("What it reads.")]
    url: Annotated[str, Describe("The page it links to.")]
    value: Annotated[int | str, Describe("The reading: a count, or an amount or a state in words.")]
    detail: NotRequired[Annotated[str, Describe("What stands under the reading.")]]
    trend: NotRequired[
        Annotated[
            CardTrend,
            Describe("Its direction of travel, which does not say whether that is good."),
        ]
    ]


CARD_TREND_VALUES = get_args(CardTrend.__value__)


def plugin_dashboard_sections() -> tuple[dict[str, Any], ...]:
    """Dashboard cards grouped by the extension that produced them.

    Attribution is authoritative: the host already knows which extension a
    provider belongs to, so a surface composing several of them never has to
    infer ownership from an id-naming convention that nothing enforces.
    """
    sections = []
    for plugin, integration in installed_integrations():
        if integration.dashboard is None:
            continue
        home = reverse(plugin.navigation[0].route) if plugin.navigation else ""
        cards = source_cards(plugin.id, plugin.name, home, integration.dashboard)
        sections.append(
            {"id": plugin.id, "label": plugin.name, "url": home or (cards[0]["url"] if cards else ""), "cards": cards}
        )
    return tuple(sections)


def gather_cards(
    sources: Iterable[tuple[str, Callable[[], Iterable[dict[str, Any]]] | None]],
) -> tuple[dict[str, Any], ...]:
    """Flatten dashboard cards from any ``(id, provider)`` sources, each already
    read through ``source_cards``, refusing an id two of them share: no one
    source owns that failure.
    """

    cards = tuple(card for _, provider in sources if provider is not None for card in provider())
    ids = [card["id"] for card in cards]
    if len(ids) != len(set(ids)):
        raise ImproperlyConfigured("Duplicate dashboard card id across HQ sections and extensions.")
    return cards


def plugin_overviews() -> tuple[dict[str, Any], ...]:
    """Typed rich overviews with attribution owned by the host registry."""
    sections = []
    for plugin, integration in installed_integrations():
        if integration.overview is None:
            continue
        overview = source_overview(plugin.id, integration.overview)
        if overview is None:
            continue
        sections.append({"id": plugin.id, "label": plugin.name, "overview": overview})
    return tuple(sections)


def _validate_dashboard_cards(cards: Iterable[object]) -> None:
    for card in cards:
        if not isinstance(card, dict) or not card.keys() >= DashboardCard.__required_keys__ - {"value"}:
            raise ImproperlyConfigured("Plugin dashboard cards require id, label, and url.")
        # Unknown keys are rejected rather than ignored: a typo'd optional key
        # would otherwise silently render nothing at all.
        unknown = card.keys() - DashboardCard.__annotations__.keys()
        if unknown:
            raise ImproperlyConfigured(f"Unknown dashboard card keys: {', '.join(sorted(unknown))}.")
        if isinstance(card["label"], Counted) == ("value" in card):
            raise ImproperlyConfigured(
                f"A dashboard card gives a value in words, or a Counted as its label and no value; got {card!r}."
            )
        value = card.get("value", "")
        if not isinstance(value, str) or value.replace(",", "").isdigit():
            raise ImproperlyConfigured(f"A dashboard card's count is a Counted as its label; got {value!r}.")
        trend = card.get("trend")
        if trend is not None and trend not in CARD_TREND_VALUES:
            raise ImproperlyConfigured(
                f"Dashboard card trend must be one of {', '.join(CARD_TREND_VALUES)}; got {trend!r}."
            )


# The tones someone has to act on, most urgent first: a neutral item is
# context, never a call to action, and is left out of Notifications entirely.
ATTENTION_ORDER = tuple(tone for tone in Tone if tone.acted_on)


def gather_notifications(
    sources: Iterable[tuple[str, str, Callable[[], Iterable[Any]] | None, tuple[str, ...]]],
) -> tuple[dict[str, Any], ...]:
    """Collect, validate, attribute and order notifications from any sources.

    One implementation for the host's sections and every extension, so no
    surface drifts on what "urgent" means, nor counts one cause as the many
    things it reaches (``one_per_cause``). ``sources`` is ``(id, label,
    provider, read_capabilities)`` per contributor.
    """

    asking = [
        (source_id, label, item)
        for source_id, label, provider, read_capabilities in sources
        if provider is not None
        for item in source_notifications(source_id, label, provider, read_capabilities)
        if item.asks
    ]
    # One cause across sources is one item, under the source of the first it reached.
    source_of = {id(item): (source_id, label) for source_id, label, item in asking}
    gathered = []
    for item in one_per_cause(item for _, _, item in asking):
        source_id, label = source_of[id(item.consequences[0] if id(item) not in source_of else item)]
        gathered.append({"finding": item, "source": label, "source_id": source_id})
    return ordered_notifications(gathered)


def ordered_notifications(entries: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Gathered entries in the one order every surface shows them: by
    severity, what needs doing before what only reports, what HQ does in one
    press (``Finding.one_press``) before what a person does elsewhere, the
    longest-standing first, then by source and title."""

    def order(entry: dict[str, Any]) -> tuple[Any, ...]:
        item = entry["finding"]
        since = item.since
        return (
            item.severity.rank,
            item.notice is not None,
            not item.one_press,
            since is None,
            since.timestamp() if since is not None else 0.0,
            entry["source"],
            item.said,
        )

    return tuple(sorted(entries, key=order))


def plugin_notifications(source_id: str | None = None, *, reader: AbstractBaseUser | AnonymousUser) -> tuple[Told, ...]:
    """The rows of ``reader``'s notifications the installed extensions' finding rules
    raise, or the one ``source_id`` names: Notifications as they read it
    (``dashboard.readable_notifications``) less what they dismissed, so a page lists
    what Notifications shows them, and an item dismissed there is gone here too
    until it comes back there.

    A notice reports something and asks for nothing, so it is not a
    decision: it is in Notifications' own section and nowhere under this name.
    """

    sources = {plugin.id for plugin in installed_plugins()} if source_id is None else {source_id}
    rows = readable_notifications(
        web_principal(reader), only=lambda row: row["source_id"] in sources and not row["notice"]
    )
    return tuple(row for row in rows if not row["dismissed"])


def plugin_outbound_work() -> tuple[Any, ...]:
    return _provided("outbound")


def plugin_sequences() -> tuple[Any, ...]:
    return _provided("sequences")


def plugin_capability_specs() -> tuple[Any, ...]:
    return _provided("capabilities")


def plugin_connection_specs() -> tuple[Any, ...]:
    return _provided("connections")


def plugin_search_definitions() -> tuple[Any, ...]:
    return _provided("search")


def plugin_capabilities(kind: str) -> frozenset[str]:
    attribute = {
        "operator": "operator_capabilities",
        "mcp_read": "mcp_read_capabilities",
    }[kind]
    return frozenset(capability for plugin in installed_plugins() for capability in getattr(plugin, attribute))


def describe_plugins() -> dict[str, Any]:
    return {
        "ok": True,
        "schema_version": PLUGIN_API_VERSION,
        "plugins": [
            {
                **asdict(plugin),
                "navigation": [asdict(item) for item in plugin.navigation],
            }
            for plugin in installed_plugins()
        ],
    }
