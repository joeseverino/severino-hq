"""A service path's vocabulary.

The hops a request takes, the routes that carry it, the certificates it meets,
and where each fact came from.
"""

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, computed_field

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.network import IGNORED, JUDGED

from .checks import Standing
from .describe import Describe
from .display_words import Code
from .entity_links import EntityLink, entity_link, kind_label
from .findings.steps import Do
from .json_schemas import ObservedMoment
from .labels import Listed, capfirst, dotted, lower_first, say
from .tables import Fact
from .tone import Phrase, Tone
lazy from .freshness import Freshness, freshness as reading_freshness
lazy from .moments import when
lazy from .references import Kind
lazy from .ui import ended

if TYPE_CHECKING:
    from .pages import PageAction
    from .standards import CheckResult


# Whether the request agrees with what the readings say about one hop. A
# comment, since the hop that holds it says so where it is published.
@dataclass(frozen=True, slots=True)
class HopCheck:
    state: Standing
    detail: Annotated[str, Describe("What the request showed beside what was read.")]
    step: Annotated[Do | None, Describe("What you do to settle a disagreement; null for none.")] = None

    @property
    def contradicted(self) -> bool:
        """The request disagrees with the readings here, so the hop is shown opened."""

        return self.state is Standing.UNMET


# A forwarded hop's role as the tone its words take.
_ROLE_TONES = {JUDGED: Tone.GOOD, IGNORED: Tone.SERIOUS}


@dataclass(frozen=True, slots=True)
class Evidence:
    """One thing the request itself carried, at the hop it belongs to."""

    label: Annotated[str, Describe("What the request carried, such as a header or an address.")]
    value: Annotated[str, Describe("Its value, as the request carried it.")]
    detail: Annotated[str, Describe("A line on what HQ makes of it; empty for none.")] = ""
    role: Annotated[
        str,
        Describe("For an address the request was forwarded through: `judged`, `proxy` or `ignored`; else empty."),
    ] = ""

    @property
    def role_said(self) -> Phrase:
        """What HQ made of a forwarded address, in words: the address it
        judges by stands out, one it ignores reads as a warning."""

        return Phrase(self.detail if self.role else "", _ROLE_TONES.get(self.role, Tone.NEUTRAL))


@dataclass(frozen=True, slots=True)
class HopSource:
    """Where HQ read a hop: a reading, or HQ's own record."""

    kind: Annotated[str, Describe("The type of the reading or record it was read from.")]
    connection: Annotated[str, Describe("The connection the reading came through; empty for HQ's own record.")] = ""
    observed_at: ObservedMoment | None = None
    declared: Annotated[
        str, Describe("The key of HQ's record it comes from, when HQ holds it rather than reads it; else empty.")
    ] = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def label(self) -> Annotated[str, Describe("That type, in words.")]:
        spec = OBSERVATIONS.get(self.kind)
        return spec.label if spec is not None else kind_label(self.kind)

    @property
    def short(self) -> str:
        """The label in a column that already names the facet: "Cloudflare Access"."""

        spec = OBSERVATIONS.get(self.kind)
        return spec.short if spec is not None else kind_label(self.kind)

    @property
    def freshness(self) -> Freshness | None:
        """How current the reading is, by its kind's line; None for a
        declaration, which is not read."""

        if self.declared or self.observed_at is None:
            return None
        return reading_freshness(self.kind, self.observed_at)

    @property
    def stale(self) -> bool:
        return bool(self.freshness and self.freshness.stale)

    @property
    def phrase(self) -> str:
        """Where the hop was read, as a step's line opens: "Read from Portainer"."""

        if self.declared:
            return f"In HQ as {self.declared}, not read"
        read = entity_link(Kind.CONNECTION, self.connection).label if self.connection else lower_first(self.label)
        return f"Read from {read}"


@dataclass(frozen=True, slots=True)
class Certificate:
    """The certificate one hop presents, or why HQ cannot say."""

    role: Annotated[str, Describe("What the certificate is at the hop, such as the edge's or the origin's.")]
    name: Annotated[str, Describe("The name the certificate is for; empty when not read.")] = ""
    issuer: Annotated[str, Describe("Who issued it; empty when not read.")] = ""
    expiry: Annotated[str, Describe("When it runs out, as read; empty when not read.")] = ""
    source: Annotated[HopSource | None, Describe("Where HQ read the certificate; null when nothing says.")] = None
    unread: Annotated[str, Describe("Why HQ cannot say what certificate the hop presents; empty when it can.")] = ""
    # The declaration the name is served with, when HQ holds one.
    record: Annotated[str, Field(exclude=True)] = ""
    # What the controller found the name serving, when it matched what HQ
    # installed: an attestation, not a declaration.
    verified_fingerprint: Annotated[str, Field(exclude=True)] = ""
    # "87 days left": the expiry as the one number worth reading at a glance.
    left: Annotated[str, Field(exclude=True)] = ""

    @property
    def link(self) -> EntityLink | None:
        return entity_link("resource", self.record) if self.record else None

    @property
    def attestation(self) -> str:
        """What the controller proved about the certificate, when it proved it."""

        if not self.verified_fingerprint:
            return ""

        confirmed = self.source.observed_at if self.source else None
        return say(t"confirmed on this site {when(confirmed)}") if confirmed else "confirmed on this site"

    @property
    def statement(self) -> str:
        """The line, and what the controller proved about it."""

        return str(dotted(self.line, self.attestation))

    @property
    def line(self) -> str:
        if self.unread:
            return capfirst(self.unread)
        detail = dotted(self.name, self.issuer)
        text = f"{self.role} certificate {detail}".strip()
        return f"{text}, {lower_first(self.expiry)}" if self.expiry else text


# What each kind of hop looks like: a symbol of static/img/icons.svg.
_HOP_ICONS = {
    "device": "laptop",
    "dns": "globe",
    "network": "network",
    "machine": "server",
    "origin": "server",
    "ingress": "proxy",
    "sign_in": "lock",
    "container": "container",
    "edge": "cloud",
    "served": "page",
    "external": "external",
    "hq": "home",
    "alias": "link",
    "redirect": "redirect",
    "observed": "eye",
}

# The values a line shows, apart from the marks that join them ("a · b", "name=value").
_WORDS = re.compile(r"[^\s·=,↔]+")


@dataclass(frozen=True, slots=True)
class Hop:
    """One thing a request meets on the way to what answers it."""

    step: str
    label: str
    name: str = ""
    link: EntityLink | None = None
    detail: str | Listed[str] = ""
    source: HopSource | None = None
    certificate: Certificate | None = None
    unread: str = ""
    # What a DNS record answers with, whatever its name says it leads to.
    answer: str = ""
    # ``(relation, link)`` for what sits over this hop: an Access application.
    overlays: tuple[tuple[str, EntityLink], ...] = ()
    # On a path walked for a request (``hq_path(request)``): what the request
    # itself carried here, whether it agrees with the readings, and the
    # checks of the request standard decided at this hop (each its
    # ``Check.hop``). See ``application.request.path``.
    evidence: tuple[Evidence, ...] = ()
    check: HopCheck | None = None
    checks: tuple[CheckResult, ...] = ()
    # On a proxy's hop: the network it lets requests in from
    # (``reach.admitted_network``), "" when it narrows nothing HQ read.
    admits: str = ""
    # What a proxy does with a request it forwards to no one address.
    does: str = ""
    # Each app of a site no one of them answers whole: its container, else its address.
    shared: tuple[str, ...] = ()
    # On a page about the name (``service_context.walked``): what the stop was
    # last read doing, and what may be asked of its record.
    states: tuple[Phrase, ...] = ()
    presses: tuple[PageAction, ...] = ()

    @property
    def record(self) -> bool:
        """Whether it was read from a record of a kind HQ can declare, over a reading that stands for one."""

        return self.source is not None and self.source.kind in PROVIDERS

    @property
    def icon(self) -> str:
        return _HOP_ICONS.get(self.step, "")

    @property
    def facts(self) -> tuple[Fact, ...]:
        """What the request carried here that neither the stop's line nor
        any of its checks already shows."""

        said = (self.name, str(self.detail), self.link.label if self.link else "")
        read = (part for result in self.checks for part in (result.reading.evidence, result.reading.unread))
        shown = set(_WORDS.findall(" ".join((*said, *read))))
        return tuple(
            Fact(item.label, Code(item.value), item.role_said) for item in self.evidence if item.value not in shown
        )

    @property
    def disagrees(self) -> str:
        """What disagrees or could not be confirmed, where its tick does not say it."""

        return self.check.detail if self.check is not None and self.check.state != Standing.MET else ""

    @property
    def reasons(self) -> tuple[str, ...]:
        """Why the stop stands as it does: what disagrees, and what HQ could not read."""

        found = [self.disagrees] if self.disagrees else []
        if self.unread:
            found.append(ended(capfirst(self.unread)))
        return tuple(dict.fromkeys(found))

    @property
    def opens(self) -> EntityLink | None:
        """The link to the stop's page, worded as what it opens, since the
        stop's line already names it."""

        if self.link is None or not self.link.url:
            return None
        return replace(self.link, label=f"Open {lower_first(self.label)} {self.link.label}")

    @property
    def marks(self) -> set[Standing]:
        """What its checks mark it with, the request's own among them: an
        unmet one of a standard marks it only where it is a fault."""

        marks = {result.reading.standing for result in self.checks if result.enforced or result.state != Standing.UNMET}
        return marks if self.check is None else marks | {self.check.state}

    @property
    def standing(self) -> str:
        """How the stop stands on a route: as the worst of its checks, else of
        its states, unavailable where HQ could not read it, and "" where
        nothing says how it stands."""

        if found := self.marks:
            return next(state for state in (Standing.UNMET, Standing.UNAVAILABLE, Standing.MET) if state in found)
        worst = Tone.worst((state.tone for state in self.states if state.tone), Tone.NEUTRAL)
        if worst is not Tone.NEUTRAL:
            return next(standing for standing in Standing if standing.tone is worst)
        if self.unread or (self.certificate is not None and self.certificate.unread):
            return Standing.UNAVAILABLE
        return ""

    @property
    def phrase(self) -> str:
        """An observed hop as a sentence fragment: its relation, and where a
        redirect sends it."""

        return f"{self.label} {self.detail}".strip() if self.detail else self.label

    @property
    def short(self) -> str:
        """The hop in the one-line path."""

        if self.step in _NAMED_BY_LABEL:
            return self.label
        if self.step in _NAMED_BY_BOTH:
            return f"{self.label} {self.name}".strip()
        return self.name or self.label


# The steps that name a container a request meets: the app's, or a sign-in's in front of it.
CONTAINERS = frozenset({"container", "sign_in"})
# The steps at which something HQ names answers in place of a machine.
ANSWERS = frozenset({"served", "external", "redirect"})
# Those that serve a site at the name itself: a redirect answers, and its site is another name's.
_SERVES = (ANSWERS - {"redirect"}) | {"hq"}
# How a step reads in the one-line path: by what it is, or by what and which.
_NAMED_BY_LABEL = frozenset({"dns", "edge", "network", "ingress"})
_NAMED_BY_BOTH = frozenset({"redirect", "served", "external"})
# Steps the one-line path leaves to the hop-by-hop view.
_DETAIL_ONLY = frozenset({"upstream"})


def last_machine(hops: tuple[Hop, ...]) -> str:
    """The machine a walk of hops ends on, or "" when it reaches none."""

    return next((hop.name for hop in reversed(hops) if hop.step == "machine" and not hop.unread), "")


@dataclass(frozen=True, slots=True)
class Forward:
    """An address a proxy forwards to, the machine it lands on and the
    container that publishes it there, each "" where HQ places none."""

    address: str
    machine: str = ""
    container: str = ""


@dataclass(frozen=True, slots=True)
class Route:
    """The hops from one DNS answer to what serves the name."""

    via: str
    hops: tuple[Hop, ...]

    @property
    def via_phrase(self) -> str:
        """``via`` inside a sentence: "internal DNS record", acronyms intact."""

        return lower_first(self.via)

    @property
    def on_machines(self) -> tuple[tuple[str, Hop], ...]:
        """Each hop, with the machine the request had reached there, "" before any."""

        machine, found = "", []
        for hop in self.hops:
            if hop.step == "machine":
                machine = hop.name
            found.append((machine, hop))
        return tuple(found)

    @property
    def step_hops(self) -> tuple[Hop, ...]:
        """The hops a reader is shown, step by step: each machine once, where a
        proxy and what it forwards to share one."""

        shown: list[Hop] = []
        machines: set[str] = set()
        for hop in self.hops:
            if hop.step == "machine" and hop.name in machines:
                continue
            if hop.step == "machine":
                machines.add(hop.name)
            shown.append(hop)
        return tuple(shown)

    @property
    def line_hops(self) -> tuple[Hop, ...]:
        """The hops the one-line route shows: the steps without the forwarding."""

        return tuple(hop for hop in self.step_hops if hop.step not in _DETAIL_ONLY)

    @property
    def ladder(self) -> tuple[tuple[Hop, str], ...]:
        """Each stop the route draws, with the line under its name: its
        detail less any part a stop before it already says (the address a
        DNS answer named, said again by the network and the machine), else
        its name where its link is labeled otherwise."""

        said: set[str] = set()
        drawn: list[tuple[Hop, str]] = []
        for hop in self.line_hops:
            label = hop.link.label if hop.link is not None else ""
            parts = tuple(map(str, hop.detail)) if isinstance(hop.detail, Listed) else (hop.detail,)
            heading = label if hop.link is not None and hop.link.url else hop.name or str(hop.detail)
            line = ""
            if hop.name and hop.detail and str(hop.detail) not in (hop.name, label):
                line = str(dotted(*(part for part in parts if part.strip() not in said)))
            elif hop.link is not None and hop.link.url and hop.name and hop.name not in (label, hop.link.identity):
                line = hop.name
            # How a container runs is said of each, however alike two of them are.
            said.update(
                part.strip() for part in (heading, *(parts if hop.step not in CONTAINERS else ())) if part.strip()
            )
            drawn.append((hop, line))
        return tuple(drawn)

    @property
    def line(self) -> str:
        return " to ".join(hop.short for hop in self.line_hops)

    @property
    def stale_reading(self) -> HopSource | None:
        """The oldest out-of-date reading the route was read from, or None."""

        stale = [
            (found.observed_at, found)
            for hop in self.hops
            if (found := hop.source) is not None and found.stale and found.observed_at is not None
        ]
        return min(stale, key=lambda each: each[0])[1] if stale else None

    @property
    def certificate(self) -> Certificate | None:
        """The certificate the client sees: the first one on the path."""

        return next((hop.certificate for hop in self.hops if hop.certificate), None)

    @property
    def certificates(self) -> tuple[Certificate, ...]:
        return tuple(hop.certificate for hop in self.hops if hop.certificate)

    @property
    def redirects_to(self) -> str:
        return next((hop.name for hop in self.hops if hop.step == "redirect"), "")

    @property
    def serves_site(self) -> bool:
        """Whether it leads to something that serves the name: a proxy, or a step that does."""

        return any(hop.step in _SERVES or (hop.step == "ingress" and hop.source) for hop in self.hops)

    @property
    def answer(self) -> str:
        """The address or name the last DNS record on the route answers with,
        "" where no record HQ reads names one."""

        return next((hop.answer for hop in reversed(self.hops) if hop.step == "dns" and hop.record), "")

    @property
    def answers(self) -> Forward:
        """Where the route lands: the last address a proxy forwards to, else
        the machine its walk ends on, each "" where HQ places none."""

        found = self.forwards
        return found[-1] if found else Forward("", last_machine(self.hops))

    @property
    def forwards(self) -> tuple[Forward, ...]:
        """Where each proxy on the route forwards to, in order; the last is
        what answers the name."""

        found: list[Forward] = []
        for hop in self.hops:
            if hop.step == "upstream":
                found.append(Forward(hop.name))
            elif found and hop.step == "machine":
                found[-1] = replace(found[-1], machine=hop.name)
            elif found and hop.step in CONTAINERS:
                found[-1] = replace(found[-1], container=hop.name)
        return tuple(found)

    @property
    def unread(self) -> tuple[str, ...]:
        found = [hop.unread for hop in self.hops if hop.unread]
        found += [cert.unread for cert in self.certificates if cert.unread]
        return tuple(dict.fromkeys(found))


@dataclass(frozen=True, slots=True)
class ServicePath:
    hostname: str
    routes: tuple[Route, ...] = ()
    # What was read and why no route could be walked, when none could: the DNS
    # kinds read that name nothing first, then the ones not read.
    unread: tuple[str, ...] = field(default=())
    # The readings that name this host as something that answers
    # (``names_services``), each as an "observed" hop.
    observed: tuple[Hop, ...] = ()
    # Where the proxy that holds the name would send it, for one no DNS record leads to.
    unled: tuple[Route, ...] = ()

    @property
    def certified_at(self) -> frozenset[tuple[str, str]]:
        """``(machine, certificate)``: each certificate HQ holds that a request
        meets on the way, by the machine it had reached there."""

        found = set()
        for route in (*self.routes, *self.unled):
            for machine, hop in route.on_machines:
                if machine and hop.certificate is not None and hop.certificate.record and not hop.certificate.unread:
                    found.add((machine, hop.certificate.record))
        return frozenset(found)

    @property
    def observed_line(self) -> Listed[str]:
        """What the observing readings say about the name, once each."""

        return dotted(*dict.fromkeys(hop.phrase for hop in self.observed))

    @property
    def primary(self) -> Route | None:
        return self.routes[0] if self.routes else None

    @property
    def line(self) -> str:
        return self.primary.line if self.primary else ""

    @property
    def certificate(self) -> Certificate | None:
        return self.primary.certificate if self.primary else None

    @property
    def redirects_to(self) -> str:
        return next((route.redirects_to for route in self.routes if route.redirects_to), "")

    @property
    def serves_site(self) -> bool:
        """Whether a site HQ knows of is served at the name. The one answer to
        it, read from where the name leads and never from how its records
        stand, so a record not checked yet makes no site of a name; what its
        health says of a name that answers is another question."""

        walked = (*self.routes, *self.unled)
        if walked:
            return any(route.serves_site for route in walked)
        # A name only readings know: what they name answers it, unless one redirects it (``detail`` says where).
        return bool(self.observed) and not any(hop.detail for hop in self.observed)

    @property
    def answers(self) -> Forward:
        """The machine and container that answer the name: where the first
        route that lands on a machine lands. What serves what is this, grouped."""

        walked = [route.answers for route in (*self.routes, *self.unled)]
        return max(walked, key=lambda found: (bool(found.machine), bool(found.address)), default=Forward(""))

    @property
    def machine(self) -> str:
        return self.answers.machine

    @property
    def shared(self) -> tuple[str, ...]:
        """Each app that answers part of the name, where no one answers it whole."""

        walked = (*self.routes, *self.unled)
        return next((hop.shared for route in walked for hop in route.hops if hop.shared), ())

    @property
    def proxied(self) -> str:
        """What the last proxy on its first route does with a request: the
        address it forwards to, else that in words; "" where none is on it."""

        found = [hop for route in (*self.routes, *self.unled)[:1] for hop in route.hops if hop.step == "ingress"]
        return self.answers.address or (found[-1].does or found[-1].name if found and found[-1].source else "")

    @property
    def ends_at(self) -> Hop | None:
        """The last hop of the first route: what answers, as far as HQ can see."""

        return self.primary.hops[-1] if self.primary and self.primary.hops else None

    @property
    def gaps(self) -> tuple[str, ...]:
        found = list(self.unread)
        for route in self.routes:
            found.extend(route.unread)
        return tuple(dict.fromkeys(found))


def dns_label(kind: str) -> str:
    """A DNS step by who can resolve it: anyone, or only the networks HQ is on."""

    provider = PROVIDERS.get(kind)
    return "External DNS" if provider is not None and provider.public_effect else "Internal DNS"


def pointing_at(link: EntityLink | None, answer: str) -> EntityLink | None:
    """A record's link worded as what it points at: the page it is on already
    names what it answers for."""

    return replace(link, label=answer) if link is not None and answer else link
