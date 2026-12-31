"""One way to name a thing on a page: its label, and where it goes.

Every entity name a page renders comes through ``entity_link(kind, identity)``,
so a name links the same way everywhere or nowhere. A node kind declares its HQ
page here; a reading or resource kind may declare an external console link,
built only from ids a record stores.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass
from typing import Annotated, Any, Protocol

lazy from django.utils.text import slugify

from hq.domains.control_plane.names import LEADS_TO, names_a_host, normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS, read_spec, registry_label
from hq.platform.application.routes import reverse
lazy from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
lazy from hq.domains.control_plane.observations.contract import ObservationRecord
lazy from hq.platform.core.models import AgentDevice

from .command_fields import Describe
from .derivations import derivation
from .labels import capfirst, human_label
from .projection import projected
from .quoted import Quoted
from .references import Kind
from .web_addresses import link_url, web_url
lazy from .agent_devices import device_anchor
lazy from .automation_adoption import generation
lazy from .capabilities import capability_spec, capability_title
lazy from .command_routes import command_url
lazy from .connections.reachable import connection_names
lazy from .domains import is_on
lazy from .infrastructure import enabled_resources
lazy from .outbound_work import job_names, reader_of
lazy from .refusal_codes import Code


@dataclass(frozen=True, slots=True)
class EntityLink:
    """A name, and the page it opens, when there is one."""

    label: Annotated[str, Describe("The name shown; never matched on, since `identity` is what addresses it.")]
    url: Annotated[str, Describe("The page the name opens: a path in HQ, or an outside address. Empty for none.")] = ""
    _: KW_ONLY
    external: Annotated[bool, Describe("Whether `url` leaves HQ, such as for a service's console.")] = False
    kind: Annotated[
        str, Describe("The type of the thing named, such as `machine` or a record's type in the registry.")
    ] = ""
    kind_label: Annotated[str, Describe("What that type is called in a sentence.")] = ""
    title: Annotated[str, Describe("The other names this one link stands for, shown on hover. Empty for none.")] = ""
    detail: Annotated[str, Describe("What a reading's record is, in a few words beside its name.")] = ""
    identity: Annotated[
        str,
        Describe(
            "What the type's page is addressed by, and what to match on: a record's key, a machine's name. "
            "Empty for a reading's record."
        ),
    ] = ""

    def __post_init__(self) -> None:
        # A thing's name is whoever named it's, shown as they wrote it.
        if type(self.label) is str:
            object.__setattr__(self, "label", Quoted(self.label))

    def __str__(self) -> str:
        return self.label


@dataclass(frozen=True, slots=True)
class NodeKind:
    """A kind of entity HQ names: what it is called, and its HQ page if it has one."""

    noun: str
    plural: str
    page: Callable[[str], str] | None = None
    # The host section its page is one of, for a kind that can be off with it; "" for one always there.
    section: str = ""

    @property
    def there(self) -> bool:
        """Whether HQ has such things now: its section is on."""

        return not self.section or is_on(self.section)


def connection_anchor(ref: str) -> str:
    """The id of a connection's row on the connections page."""

    slug = "".join(char if char.isalnum() else "-" for char in str(ref).lower())
    return f"connection-{slug.strip('-')}"


def _connection_page(ref: str) -> str:
    return f"{reverse('control_plane:connections')}#{connection_anchor(ref)}"


def _service_page(hostname: str) -> str:
    # A wildcard or a metadata name (``_dmarc``, ``sig1._domainkey``) is not a host.
    if "*" in hostname or not names_a_host(hostname):
        return ""
    return reverse("control_plane:service", kwargs={"hostname": normalized_hostname(hostname)})


def _device(node_id: str) -> tuple[int, str] | None:
    """An agent's tailnet device by its node id: its row's key and the name the tailnet gave it."""

    return _devices().get(node_id)


@projected
def _devices() -> dict[str, tuple[int, str]]:
    return {node_id: (key, name) for key, node_id, name in AgentDevice.objects.values_list("pk", "node_id", "name")}


def _device_page(node_id: str) -> str:
    found = _device(node_id)
    return f"{reverse('agent_policy')}#{device_anchor(found[0])}" if found else ""


def _device_label(node_id: str) -> str:
    found = _device(node_id)
    return (found[1] or node_id) if found else node_id


def _command_page(name: str) -> str:
    # A function of its own, so loading this module loads no command registry. A
    # refused visit names the permission it lacked, which has no page.
    return command_url(name) if capability_spec(name) else ""


def _command_label(name: str) -> str:
    return capability_title(name)


NODE_KINDS: Mapping[str, NodeKind] = {
    Kind.CONTROLLER: NodeKind("controller", "controllers"),
    Kind.CONNECTION: NodeKind("connection", "connections", _connection_page),
    Kind.MACHINE: NodeKind(
        "machine",
        "machines",
        lambda name: reverse("control_plane:machine", kwargs={"name": name}),
    ),
    Kind.SERVICE: NodeKind("service", "services", _service_page),
    Kind.ZONE: NodeKind("domain", "domains", lambda zone: reverse("zones:detail", kwargs={"zone": zone})),
    # Named by its certificate record's key, whose page is the certificate's.
    Kind.CERTIFICATE: NodeKind(
        "certificate",
        "certificates",
        lambda key: reverse("control_plane:detail", kwargs={"key": key}),
    ),
    Kind.ABILITY: NodeKind("reading", "readings"),
    Kind.RESOURCE: NodeKind(
        "record",
        "records",
        lambda key: reverse("control_plane:detail", kwargs={"key": key}),
    ),
    Kind.REGISTRY: NodeKind("lookup", "lookups"),
    # Not a topology node; named on pages all the same.
    Kind.PROJECT: NodeKind(
        "project", "projects", lambda slug: reverse("projects:detail", kwargs={"slug": slug}), section="hq.projects"
    ),
    # The records: each names its own page, so a record's name is a link wherever it is said.
    Kind.ASSET: NodeKind(
        "asset", "assets", lambda slug: reverse("assets:detail", kwargs={"slug": slug}), section="hq.assets"
    ),
    Kind.WRITEUP: NodeKind(
        "writeup or page",
        "writeups and pages",
        lambda slug: reverse("content:detail", kwargs={"slug": slug}),
        section="hq.content",
    ),
    Kind.DOCUMENT: NodeKind(
        "document",
        "documents",
        lambda doc_id: reverse("docs_index:detail", kwargs={"doc_id": doc_id}),
        section="hq.docs",
    ),
    Kind.EXPENSE: NodeKind(
        "expense", "expenses", lambda pk: reverse("expenses:detail", kwargs={"pk": pk}), section="hq.expenses"
    ),
    Kind.RECEIPT: NodeKind(
        "receipt", "receipts", lambda pk: reverse("receipts:detail", kwargs={"pk": pk}), section="hq.receipts"
    ),
    Kind.MESSAGE: NodeKind(
        "message", "messages", lambda pk: reverse("contacts:detail", kwargs={"pk": pk}), section="hq.contacts"
    ),
    Kind.RUN: NodeKind("run", "runs", lambda pk: reverse("jobs:run", kwargs={"pk": pk})),
    Kind.TARGET: NodeKind("account or item", "accounts and items"),
    Kind.DEPENDENCY: NodeKind("not in HQ", "not in HQ"),
    Kind.CAPABILITY: NodeKind("command", "commands", _command_page),
    Kind.DEVICE: NodeKind("device", "devices", _device_page),
    Kind.PROVIDER: NodeKind("provider", "providers"),
    Kind.REFUSAL: NodeKind("refusal", "refusals"),
    Kind.SECTION: NodeKind("section", "sections"),
}


def _refusal_label(code: str) -> str:
    """A refusal's code in the words it declares; a reason no code names as stored."""

    known = next((each for each in Code if each == code), None)
    return capfirst(known.said) if known is not None else code


def page_url(kind: str, identity: str) -> str:
    """The HQ page of the thing of ``kind`` named ``identity``, as ``NODE_KINDS``
    declares it; "" for a kind with none or whose section is off. Raises ``KeyError`` for a kind it lacks."""

    node = NODE_KINDS[kind]
    return node.page(identity) if node.page and identity and node.there else ""


def record_name(kind: str, spec: Mapping[str, Any], key: str = "", *, leads: bool = True) -> str:
    """The name a record stands for, from its settings; its key when it has none.

    A key is HQ's filing; a person knows a record by the name it answers for:
    its provider's declared ``name``, else its first hostname and where that
    leads, else its own ``name``. ``leads=False``
    leaves out where the name leads.
    """

    provider = PROVIDERS.get(kind)
    if provider is None:
        return key

    def named(spec: dict[str, Any]) -> str:
        if provider.name is not None:
            return str(provider.name(spec) or key)
        names = [str(name) for name in provider.hostnames(spec)] if provider.hostnames else []
        if names:
            leads_to = provider.origin(spec) if provider.origin and leads else ""
            return f"{names[0]}{LEADS_TO}{leads_to}" if leads_to else names[0]
        return str(spec.get("name") or "")

    return read_spec(kind, spec, named) or key


# A record is named by its settings, a playbook's by its adopted title.
@derivation(
    "infrastructure.record_names",
    reads=(
        "control_plane.ManagedResource",
        "control_plane.ProviderConnection",
        "control_plane.AdoptedCatalog",
    ),
    vary=lambda: (generation(),),
    ahead=0,
)
def record_names() -> Mapping[str, str]:
    """Every tracked record's name by its key, so naming one reads no record.
    One switched off in HQ is left out and keeps its key; the pages that list
    those pass the name themselves.
    """

    return {
        resource.key: record_name(resource.kind, resource.spec or {}, resource.key) for resource in enabled_resources()
    }


def named_record(resource: str, identity: str) -> str:
    """What a person calls the record of ``resource`` filed as ``identity``,
    where ``resource`` lists a kind named by more than its identity; else ""."""

    kind = next((kind for kind, node in NODE_KINDS.items() if node.plural == resource and kind in _NAMED), "")
    return _NAMED[kind](identity) if kind else ""


def node_name(node: Any) -> str:
    """What a page calls a topology node: a record by the name it stands for."""

    return node.name or node.label


def record_label(key: str) -> str:
    """What a person calls the record filed as ``key``; the key itself for one HQ does not track."""

    return record_names().get(key, key) if key else key


def _connection_label(ref: str) -> str:
    return connection_names().get(ref, ref) if ref else ref


def kind_label(kind: str) -> str:
    """What a kind is called in a sentence. Never the identifier itself."""

    if kind in NODE_KINDS:
        return capfirst(NODE_KINDS[kind].noun)
    # A reading only HQ's own work takes is called what that work is.
    if kind not in PROVIDERS and kind not in OBSERVATIONS and (reader := reader_of(kind)):
        return job_names()[reader]
    # A connection's records are of the kind its provider is, called what its connection is.
    if kind in CONNECTION_LABELS:
        return provider_label(kind)
    return registry_label(kind)


def provider_label(provider: str) -> str:
    """What a provider is called: its connection's label, else its name in words ("host" is "Host")."""

    return CONNECTION_LABELS.get(provider, human_label(provider))


# A kind whose identity is HQ's filing of it, by what a person calls it instead.
_NAMED: Mapping[str, Callable[[str], str]] = {
    Kind.RESOURCE: record_label,
    Kind.CONNECTION: _connection_label,
    Kind.CAPABILITY: _command_label,
    Kind.DEVICE: _device_label,
    Kind.PROVIDER: provider_label,
    Kind.REFUSAL: _refusal_label,
}


def entity_link(
    kind: str,
    identity: str,
    *,
    record: ObservationRecord | None = None,
    label: str = "",
) -> EntityLink:
    """The link for one thing of ``kind``.

    ``identity`` is what the kind's page is addressed by: a machine's name, a
    hostname, a domain, a connection ref, a declaration key. A reading or a
    swept record passes ``record``; its label defaults to the reading's title
    and its link is the provider console, when the record holds the ids.
    Raises ``KeyError`` for a kind no registry knows.
    """

    identity = str(identity or "")
    node = NODE_KINDS.get(kind)
    if node is not None:
        named = _NAMED.get(kind, str)(identity)
        return EntityLink(
            label=label or named,
            url=page_url(kind, identity),
            kind=kind,
            kind_label=kind_label(kind),
            title=identity if named != identity else "",
            identity=identity,
        )
    spec = OBSERVATIONS.get(kind)
    if spec is not None:
        url = web_url(spec.console(record)) if record is not None else ""
        return EntityLink(
            label=label or (spec.title(record) if record is not None else "") or identity or spec.label,
            url=url,
            external=bool(url),
            kind=kind,
            kind_label=spec.label,
            detail=spec.describe(record) if record is not None else "",
        )
    provider = PROVIDERS.get(kind)
    if provider is not None:
        if record is None:
            # A declaration: its page in HQ. A caller that names it spares
            # the read of every record its name would otherwise come from.
            named = label or record_label(identity)
            return EntityLink(
                label=named,
                url=page_url(Kind.RESOURCE, identity),
                kind=kind,
                kind_label=kind_label(kind),
                title=identity if named != identity else "",
                identity=identity,
            )
        url = web_url(provider.console(record.stored())) if provider.console else ""
        return EntityLink(
            label=label or identity,
            url=url,
            external=bool(url),
            kind=kind,
            kind_label=kind_label(kind),
        )
    raise KeyError(f"No registry declares the kind {kind!r}.")


def container_link(host: str, name: str, watcher: str = "") -> EntityLink:
    """A container by its name: its own page when a record tracks it
    (``watcher``), else its row on its machine's page, which every container
    has. No link when neither is known."""

    if watcher:
        return entity_link("resource", watcher, label=name)
    page = page_url(Kind.MACHINE, host) if name else ""
    return EntityLink(
        label=name,
        url=f"{page}#container-{slugify(name)}" if page else "",
        kind="resource",
        kind_label="Container",
    )


def port_anchor(number: int) -> str:
    """The id of a port's row on its machine's page."""

    return f"port-{number}"


def way_out_anchor(rule: str) -> str:
    """The id of the row of a rule that lets something out, on its machine's page."""

    return f"out-{slugify(rule)}"


def firewall_rule_link(machine: str, rule: str, ports: Sequence[int], *, out: bool) -> EntityLink:
    """A rule of a machine's firewall by its name, at its row on the machine's page."""

    anchor = way_out_anchor(rule) if out or not ports else port_anchor(ports[0])
    return EntityLink(label=rule, url=f"{page_url(Kind.MACHINE, machine)}#{anchor}", kind_label="Firewall rule")


def declared_link(label: str, url: str = "", kind: str = "target") -> EntityLink:
    """A name an emitter declared with its own url: a connection's target.

    The url is kept, marked external when it leaves HQ.
    """

    url = link_url(url)
    return EntityLink(
        label=label,
        url=url,
        external=bool(web_url(url)),
        kind=kind,
        kind_label=kind_label(kind),
    )


class Addressed(Protocol):
    """A record with a page of its own, as Django declares one."""

    def get_absolute_url(self) -> str:
        """The address of the record's own page."""


def page_of(row: object) -> str:
    """The address of a record's own page, or "" for a model that declares none, as Django leaves each to."""

    return str(row.get_absolute_url()) if hasattr(row, "get_absolute_url") else ""


def record_link(row: Addressed, section: str = "") -> EntityLink:
    """A record by its own page, the address its model declares, so no page
    spells the record's route and key. ``section`` is the part of the page
    the link opens at (``updates`` for ``#updates``)."""

    url = row.get_absolute_url()
    meta = getattr(row, "_meta", None)
    return EntityLink(
        label=str(row),
        url=f"{url}#{section}" if section else url,
        kind=meta.label_lower if meta else "",
        kind_label=capfirst(meta.verbose_name) if meta else "",
        identity=str(getattr(row, "pk", "") or ""),
    )


def node_link(node: Any) -> EntityLink:
    """The link for a topology node.

    A node carries the url its builder gave it: an estate node's comes from
    ``entity_link``, a declaration's from its provider's ``home``. A node kind
    with an HQ page and no url gets that page; a url that leaves HQ is marked
    external.
    """

    url = node.url or (page_url(node.kind, node.label) if node.kind in NODE_KINDS else "")
    # A declaration is named by its provider's label, not "Resource".
    registry_kind = node.kind_key
    named = registry_kind if registry_kind in PROVIDERS or registry_kind in OBSERVATIONS else node.kind
    # A declaration's node is labeled by its key, which is what a command
    # is addressed by. A page names it by what it stands for.
    shown = node_name(node)
    return EntityLink(
        label=shown,
        url=url,
        external=bool(web_url(url)),
        kind=node.kind,
        kind_label=kind_label(named),
        title=node.label if shown != node.label else "",
        identity=node.label,
    )
