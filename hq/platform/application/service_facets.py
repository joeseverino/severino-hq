"""One facet of a service: what each kind of declaration says about a name, and the zone that holds it."""

from dataclasses import dataclass, field
from typing import Any

from hq.domains.control_plane.names import in_zone
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_spec import NameContext
from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.control_plane.observations import OBSERVATIONS

from .absence import NOT_SET_UP, Absent
from .containers.running import Running
from .entity_links import EntityLink, entity_link, kind_label, provider_label
from .facts import Joined, stored_snapshots
from .labels import dotted, lower_first
from .moments import moment
from .service_declarations import Claim
from .tone import Phrase, Tone
lazy from .connections.rows import connection_rows
lazy from .naming import public_zones_declared
lazy from .pages import PageAction
lazy from .resource_capabilities import CREATE_CAPABILITY


@dataclass(frozen=True, slots=True)
class ReadingLine:
    """The readings of one kind that supply a facet, as one line."""

    label: str
    detail: str = ""
    relation: str = ""
    # The earliest expiry among them, as a person reads it.
    expiry: str = ""
    # Whether ``detail`` names issuers rather than the records themselves.
    issued: bool = False
    # Each record, through the link builder.
    entities: tuple[EntityLink, ...] = ()
    stale: bool = False

    @property
    def hint(self) -> str:
        return str(dotted(self.relation, f"earliest {lower_first(self.expiry)}")) if self.expiry else self.relation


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

    @property
    def present(self) -> bool:
        return bool(self.claims)

    @property
    def absent(self) -> Absent | None:
        """Why the name has none of it, where nothing declares it."""

        return None if self.present else NOT_SET_UP

    @property
    def reading_lines(self) -> tuple[ReadingLine, ...]:
        """One line per reading kind: its short label, issuers or titles, earliest expiry."""

        by_kind: dict[str, list[Joined]] = {}
        for item in self.readings:
            by_kind.setdefault(item.kind, []).append(item)
        lines = []
        for items in by_kind.values():
            spec = items[0].spec
            issuers = tuple(dict.fromkeys(item.issuer for item in items if item.issuer))
            titles = tuple(dict.fromkeys(item.title for item in items if item.title))
            dated = [(when, item) for item in items if (when := moment(item.expires))]
            earliest = min(dated, key=lambda pair: pair[0])[1].expiry if dated else ""
            lines.append(
                ReadingLine(
                    label=spec.short,
                    detail=", ".join(issuers or titles),
                    relation=items[0].relation,
                    expiry=earliest,
                    issued=bool(issuers),
                    entities=tuple(dict.fromkeys(entity_link(item.kind, "", record=item.record) for item in items)),
                    stale=any(item.stale for item in items),
                )
            )
        return tuple(lines)

    @property
    def not_visible(self) -> Phrase:
        """Why nothing HQ reads could show this facet, or "" when something could.

        "" when a connected kind supplies the facet: then an empty facet means
        nothing is declared or found. Otherwise names the connections to add,
        or the connected ones whose credential does not read it.
        """

        kinds: list[str] = []
        providers: list[str] = []
        for kind, provider in PROVIDERS.items():
            if (provider.facet == self.id and provider.sweeps) or kind in SWEPT_INTO.get(self.id, ()):
                kinds.append(kind)
                providers.extend(provider.connection_providers)
        for kind, spec in OBSERVATIONS.items():
            if spec.facet == self.id:
                kinds.append(kind)
                if spec.provider:
                    providers.append(spec.provider)
        if not providers or connected_kinds() & set(kinds):
            return Phrase("")
        held = {row.provider for row in connection_rows()}
        missing = [provider_label(p) for p in dict.fromkeys(providers) if p not in held]
        if missing:
            return Phrase(f"Connect {' or '.join(missing)} to see it.", Tone.NEUTRAL)
        unread = [provider_label(p) for p in dict.fromkeys(providers)]
        return Phrase(f"Not read through {' or '.join(unread)} yet.", Tone.NEUTRAL)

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
                if provider.facet == self.id and provider.seed is not None and not self._refused(provider)
            )
        )

    @property
    def additions(self) -> tuple[PageAction, ...]:
        """The create command's control for each ``declarable`` kind, its form seeded with the name."""

        hostname = self.context.hostname
        return tuple(
            add
            for kind, _label in self.declarable
            if (add := PageAction.command(CREATE_CAPABILITY, variant=kind, query={"kind": kind, "hostname": hostname}))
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
                if provider.facet == self.id and provider.seed is not None and (refused := self._refused(provider))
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
        """``good``, ``attention`` or ``serious``: blank when nothing supplies it.

        Blank rather than a state, because an absence is not a health reading.
        Coloring "no certificate declared" as a failure would claim HQ had
        looked at something and found it wrong, when in fact there is nothing to
        look at, and the two call for different reactions.
        """

        if not self.claims:
            return ""
        states = {claim.health["state"] for claim in self.claims}
        if "degraded" in states:
            return Tone.SERIOUS
        return Tone.ATTENTION if states - {"healthy"} else Tone.GOOD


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
SWEPT_INTO = {RUNTIME_FACET: (CONTAINER_KIND,)}
