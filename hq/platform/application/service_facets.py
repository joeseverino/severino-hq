"""One facet of a service: what each kind of declaration says about a name, and the zone that holds it."""

from dataclasses import dataclass, field
from functools import cache
from typing import Any

from hq.domains.control_plane.names import in_zone
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_spec import NameContext
from hq.domains.control_plane.providers import PROVIDERS, service_facets
lazy from hq.domains.control_plane.observations import OBSERVATIONS

from .absence import NOT_SET_UP, Absent
from .containers.running import Running
from .entity_links import EntityLink, entity_link, kind_label, provider_label
from .facts import Joined, stored_snapshots
from .labels import dotted, lower_first
from .service_declarations import Claim
from .tone import Phrase, Tone
lazy from .action_links import Press
lazy from .certificate_expiry import serving_of
lazy from .naming import public_zones_declared
lazy from .page_reads import here, readers
lazy from .pages import PageAction
lazy from .paths import routing
lazy from .resource_capabilities import CREATE_CAPABILITY


@dataclass(frozen=True, slots=True)
class ReadingLine:
    """The readings of one kind that supply a facet, as one line."""

    label: str
    detail: str = ""
    relation: str = ""
    # When the one that serves the name runs out, as a person reads it.
    expiry: str = ""
    # Whether ``detail`` names issuers rather than the records themselves.
    issued: bool = False
    # Each record, through the link builder.
    entities: tuple[EntityLink, ...] = ()
    stale: bool = False

    @property
    def hint(self) -> str:
        return str(dotted(self.relation, lower_first(self.expiry)))


@dataclass(frozen=True, slots=True)
class ServiceFacet:
    """One thing that has to be true for a hostname to answer, and whether it is."""

    id: str
    label: str
    claims: tuple[Claim, ...] = ()
    # What HQ can see supplying this that no declaration accounts for. A facet
    # has three states, not two: declared, found, and absent. Collapsing the
    # middle one into absent reports a running service as missing, and offers to
    # build a second of what is already there.
    observed: Running | None = None
    # The machine whatever supplies this facet runs on. Held here so the card
    # links it once, whether the container is declared or merely observed.
    machine: Any = None
    # What HQ knows about this name. Held so ``declarable`` can ask each
    # provider whether it could actually supply it: an offer that cannot work
    # is worse than no offer, and only the provider knows which is which.
    context: NameContext = field(default_factory=NameContext)
    # Readings joined to the name that supply this facet: an edge certificate,
    # a tunnel. Observed, never a claim.
    readings: tuple[Joined, ...] = ()
    # Whether the name's own path shows it with no record to name: the certificate
    # a proxy serves of its own, or where its server found the name leading.
    on_path: bool = False

    @property
    def declared(self) -> bool:
        return bool(self.claims)

    @property
    def present(self) -> bool:
        """Whether anything supplies it: a declaration, what HQ reads, or a
        record that routes the name, declared or not, which its path follows."""

        return (
            self.declared
            or self.on_path
            or bool(self.observed or self.readings)
            or any(routing(self.context.hostname, self.id))
        )

    @property
    def missing(self) -> bool:
        """Whether nothing declares it, and what HQ sees supplying it is either
        nothing or a container to take on."""

        return not self.declared and (bool(self.observed) or (self.here and not self.present))

    @property
    def absent(self) -> Absent | None:
        """Why the name has none of it, where nothing supplies it."""

        return None if self.present else NOT_SET_UP

    @property
    def reading_lines(self) -> tuple[ReadingLine, ...]:
        """One line per reading kind: its short label, issuers or titles, and the expiry of the one that serves."""

        by_kind: dict[str, list[Joined]] = {}
        for item in self.readings:
            by_kind.setdefault(item.kind, []).append(item)
        lines = []
        for items in by_kind.values():
            spec = items[0].spec
            issuers = tuple(dict.fromkeys(item.issuer for item in items if item.issuer))
            titles = tuple(dict.fromkeys(item.title for item in items if item.title))
            lines.append(
                ReadingLine(
                    label=spec.short,
                    detail=", ".join(issuers or titles),
                    relation=items[0].relation,
                    expiry=serving_of(items).expiry,
                    issued=bool(issuers),
                    entities=tuple(dict.fromkeys(entity_link(item.kind, "", record=item.record) for item in items)),
                    stale=any(item.stale for item in items),
                )
            )
        return tuple(lines)

    @property
    def here(self) -> bool:
        """Whether the install has a tool that could show it."""

        return here(supplying(self.id))

    @property
    def not_visible(self) -> Phrase:
        """That no connection the install has reads what supplies this yet, or
        "" when one does: then an empty facet means nothing is declared or found."""

        kinds = supplying(self.id)
        if connected_kinds() & set(kinds):
            return Phrase("")
        unread = [provider_label(each) for each in readers(kinds) if here((each,))]
        return Phrase(f"Not read through {' or '.join(unread)} yet." if unread else "", Tone.NEUTRAL)

    @property
    def declarable(self) -> tuple[tuple[str, str], ...]:
        """``(kind, label)`` for each provider that could supply this facet.

        Read from the registry rather than listed here, so the offer to add one
        covers every registered provider that can be seeded from a hostname.
        Each offer carries the provider's label, never its identifier.
        """

        public_first = self._in_public_zone()
        return tuple(
            (kind, label)
            for _first, kind, label in sorted(
                # Only the first letter is lowered, so an acronym in the
                # label keeps its capitals.
                (
                    not (public_first and provider.public_effect),
                    kind,
                    lower_first(kind_label(kind)),
                )
                for kind, provider in PROVIDERS.items()
                if provider.facet == self.id
                and provider.seed is not None
                and here((kind,))
                and not self._refused(provider)
            )
        )

    @property
    def additions(self) -> tuple[PageAction, ...]:
        """The create command's control for each ``declarable`` kind, its form seeded with the name."""

        hostname = self.context.hostname
        return tuple(
            add
            for kind, _label in self.declarable
            if (
                add := PageAction.of(Press(CREATE_CAPABILITY, given={"kind": kind, "hostname": hostname}, variant=kind))
            )
        )

    def _in_public_zone(self) -> bool:
        """Whether the name sits in a public zone HQ holds: one a connected
        credential edits, or one a public zone declaration manages. There a
        public provider is offered first."""

        name = self.context.hostname
        if not name:
            return False
        return bool(zone_holding(name, {*self.context.public_zones, *public_zones_declared()}))

    @property
    def unavailable(self) -> tuple[tuple[str, str], ...]:
        """``(label, reason)`` for providers this name rules out.

        Said rather than silently dropped. A `.home.arpa` service losing its
        Let's Encrypt option without explanation looks like a missing feature,
        and the sentence is what turns it into an answer: it names the
        alternative that does work.
        """

        return tuple(
            sorted(
                (kind_label(kind), refused)
                for kind, provider in PROVIDERS.items()
                if provider.facet == self.id
                and provider.seed is not None
                and here((kind,))
                and (refused := self._refused(provider))
            )
        )

    def _refused(self, provider) -> str:
        if provider.applies is None:
            return ""
        try:
            return provider.applies(self.context)
        except KeyError, TypeError, ValueError:
            return ""

    @property
    def routes(self) -> bool:
        """Whether providers of this facet exist to say where a name is served.

        Tells a facet that is missing from one that cannot apply. What runs a
        name is where it is served, so the runtime facet always routes.
        """

        return self.id == RUNTIME_FACET or any(
            provider.origin is not None for provider in PROVIDERS.values() if provider.facet == self.id
        )

    @property
    def state(self) -> str:
        """``good``, ``attention`` or ``serious``: blank when nothing supplies
        it, or when what does is not read now.

        Blank rather than a state, because an absence is not a health reading.
        Coloring "no certificate declared" as a failure would claim HQ had
        looked at something and found it wrong, when in fact there is nothing to
        look at, and the two call for different reactions.
        """

        if not self.claims:
            return ""
        states = {claim.health["state"] for claim in self.claims}
        if states & {"degraded", "stopped"}:
            return Tone.SERIOUS
        if states - {"healthy", "unread"}:
            return Tone.ATTENTION
        return "" if "unread" in states else Tone.GOOD


def zone_holding(hostname: str, zones) -> str:
    """The most specific of ``zones`` holding ``hostname``, or ""."""

    return next(
        (name for name in sorted(zones, key=len, reverse=True) if in_zone(hostname, name)),
        "",
    )


def connected_kinds() -> frozenset[str]:
    """Inventory kinds a connected credential reads."""

    return frozenset(kind for kind, rows in stored_snapshots().items() if any(row.connected for row in rows))


RUNTIME_FACET = "runtime"
DNS_FACET = "dns"
CERTIFICATE_FACET = "certificate"

# The sweeps that fill a facet without declaring one: a container names a
# machine and a container, not a hostname, and the origin ties it to a name.
_SWEPT_INTO = {RUNTIME_FACET: (CONTAINER_KIND,)}


@cache
def supplying(facet_id: str) -> tuple[str, ...]:
    """The kinds a connection reads that show one facet."""

    return (
        *(kind for kind, spec in PROVIDERS.items() if spec.facet == facet_id and spec.sweeps),
        *_SWEPT_INTO.get(facet_id, ()),
        *(kind for kind, spec in OBSERVATIONS.items() if spec.facet == facet_id),
    )


def facets_here() -> tuple[tuple[str, str], ...]:
    """Each facet, with its label, that a tool of the install could show."""

    return tuple((facet_id, label) for facet_id, label in service_facets() if here(supplying(facet_id)))
