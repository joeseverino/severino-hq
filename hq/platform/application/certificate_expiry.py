"""Certificates a reading reports, near or past expiry, about the connection that read each.

A certificate a proxy serves counts too, since it may be read nowhere else.
"""

from collections.abc import Callable, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from django.utils.text import get_text_list

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord
from hq.domains.control_plane.provider_adapters.contracts import ServedCertificate
from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
lazy from hq.domains.control_plane.provider_spec import expiry_phrase

from .answer_clock import reached
from .entity_links import node_link
from .expiry import days_until
from .facts import Joined, readings, stands, stored_snapshots
from .findings.model import Finding, FindingEstate, FindingRule, Level
from .findings.steps import Do, Runs, Yours
from .labels import lower_first, prose
from .moments import expiry_words, moment
from .projection import projected
from .thresholds import Threshold
from .tone import Tone
from .topology_model import TopologyNode
from .ui import ended
lazy from .infrastructure import enabled_resources
lazy from .topology_estate import readers_of

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory

# A provider that renews on its own does so with thirty days left; a
# certificate still inside three weeks of expiry missed that renewal.
WARN_DAYS = Threshold(21, "days")
SERIOUS_DAYS: Threshold = Threshold(7, "days")
# The life of the certificate those are declared for. One valid for less is held
# to the same share of its own, since it is renewed that much later.
LIFE_DAYS = Threshold(90, "days")
SHORTER: str = f"less for one valid under {LIFE_DAYS}"
RULE = "certificate-expiring"
NEAR = Level(Tone.ATTENTION, f"a certificate expires within {WARN_DAYS}, {SHORTER}")
IN_USE = Level(Tone.SERIOUS, f"a certificate in use expires within {SERIOUS_DAYS}, {SHORTER}")


def near(expires: datetime, bar: Threshold[int], life: timedelta | None = None) -> bool:
    """Whether a certificate that ``expires`` then has no more left than
    ``bar``, or than the same share of its own ``life`` where that is less."""

    if life is None:
        return days_until(expires) <= bar.value
    return reached(expires - min(timedelta(days=bar.value), life * (bar.value / LIFE_DAYS.value)))


@dataclass(frozen=True, slots=True)
class HeldCertificate:
    """One certificate that states an expiry, as a connection holds it."""

    kind: str
    title: str
    expires: datetime
    names: tuple[str, ...] = ()
    issuer: str = ""
    life: timedelta | None = None
    # What renews it with nobody asking; "" for one somebody renews.
    renewed_by: str = ""


def held(nodes: dict[str, TopologyNode]) -> tuple[tuple[str, HeldCertificate], ...]:
    """Each certificate that states an expiry, by the node that holds it: each
    a reading lists, then each a proxy serves with that its connection did not
    already list. Placing one makes sure its reader's node stands in ``nodes``.
    """

    readers, holders = readers_of(nodes)
    found: list[tuple[str, HeldCertificate]] = []
    seen: set[tuple[str, str, datetime]] = set()
    for certificate, node_ids in (*_read(readers), *_served(holders)):
        for node_id in node_ids:
            key = (node_id, certificate.title, certificate.expires)
            if node_id in nodes and key not in seen:
                seen.add(key)
                found.append((node_id, certificate))
    return tuple(found)


Found = Iterator[tuple[HeldCertificate, tuple[str, ...]]]


def _read(readers) -> Found:
    """Each certificate a reading lists, and the nodes that read it."""

    for kind, spec in OBSERVATIONS.items():
        if spec.facet != "certificate":
            continue
        for joined in readings().of(spec.record):
            if joined.expires is None:
                continue
            certificate = HeldCertificate(kind, joined.title, joined.expires, joined.keys.hostnames, joined.issuer)
            yield certificate, tuple(readers(joined))


class ProxyServed(NamedTuple):
    """The certificate one proxy's record says it serves its names with."""

    snapshot: ProviderInventory
    record: ObservationRecord
    certificate: ServedCertificate


@projected
def served_by_proxies() -> dict[str, list[ProxyServed]]:
    """By name, what each proxy that routes it serves it with, a failed read's
    last held records included.

    HQ never holds a certificate it did not issue, so for one of those this
    is all HQ knows of it.
    """

    found: dict[str, list[ProxyServed]] = {}
    for kind, provider in PROVIDERS.items():
        if (reads := provider.served_certificate) is None:
            continue
        for snapshot in stored_snapshots().get(kind, ()):
            for record in snapshot.loaded:
                if (served := reads(record)) is not None:
                    for name in served.hostnames:
                        found.setdefault(normalized_hostname(name), []).append(ProxyServed(snapshot, record, served))
    return found


def _served(holders) -> Found:
    """Each certificate a proxy serves with, every name it serves with it, and
    the nodes the proxy was read through. No other reading lists one HQ
    neither issued nor manages."""

    found: dict[tuple[str, tuple[str, str, datetime]], tuple[set[str], ServedCertificate]] = {}
    for name, proxies in served_by_proxies().items():
        for snapshot, record, served in proxies:
            if not stands(snapshot) or served.unread or served.expires_on is None:
                continue
            for node_id in holders(PROVIDERS[snapshot.kind], record):
                key = (snapshot.kind, served.name, served.expires_on)
                found.setdefault((node_id, key), (set(), served))[0].add(name)
    for (node_id, key), (names, served) in found.items():
        yield HeldCertificate(*key, tuple(sorted(names)), served.issuer, served.life, served.renewed_by), (node_id,)


def _held_on(estate: FindingEstate) -> Iterator[tuple[TopologyNode, HeldCertificate]]:
    """What ``held`` finds, by node in the projection's order."""

    nodes = {node.id: node for node in estate.nodes()}
    by_node: dict[str, list[HeldCertificate]] = {}
    for node_id, certificate in held(dict(nodes)):
        by_node.setdefault(node_id, []).append(certificate)
    for node_id, node in nodes.items():
        for certificate in by_node.get(node_id, ()):
            yield node, certificate


def serving[T](found: Iterable[tuple[Hashable, datetime, T]]) -> list[T]:
    """Of the certificates ``found``, each with the name it is read for and
    when it expires, the one that serves each name.

    A reading can hold several for one name (an edge certificate beside the
    older one it replaced), and the name is served by the one that runs out
    last; of two that run out together, the first read.
    """

    latest: dict[Hashable, tuple[datetime, T]] = {}
    for name, expires, item in found:
        if name not in latest or expires > latest[name][0]:
            latest[name] = (expires, item)
    return [item for _expires, item in latest.values()]


def serving_of(found: Sequence[Joined]) -> Joined:
    """Of the certificate readings ``found`` for one name, the one that serves
    it; the first where none says when it expires."""

    dated = [("", when, joined) for joined in found if (when := moment(joined.expires))]
    return serving(dated)[0] if dated else found[0]


def expiring(estate: FindingEstate) -> tuple[Finding, ...]:
    """A certificate a connection serves its names with, or one that serves
    none, near its expiry (``near``) or past it. One HQ renews is its
    renewal's (``certificate_renewal``)."""

    return judged(_held_on(estate))


def judged(found: Iterable[tuple[Any, HeldCertificate]]) -> tuple[Finding, ...]:
    """Each certificate ``found``, by the node that holds it, near its expiry
    or past it."""

    held_now = serving(
        (_served_as(node, certificate), certificate.expires, (node, certificate)) for node, certificate in found
    )
    alike: dict[tuple[str, str, str], list[tuple[Any, HeldCertificate]]] = {}
    for node, certificate in held_now:
        if near(certificate.expires, WARN_DAYS, certificate.life):
            alike.setdefault(_reads_as(certificate), []).append((node, certificate))
    findings = []
    for group in alike.values():
        said = _telling(group) if len(group) > 1 else None
        findings += [
            _finding(node, certificate, apart=said(node, certificate) if said else ("", ""))
            for node, certificate in group
        ]
    return tuple(sorted(findings, key=lambda item: item.said))


def _served_as(node, certificate: HeldCertificate) -> tuple[Any, ...]:
    """The name a certificate on ``node`` is judged under: its kind and the
    first name it serves, as the estate's edge certificates are. One that
    serves no name stands for none, so it is judged alone."""

    if certificate.names:
        return (node.id, certificate.kind, certificate.names[0])
    return (node.id, certificate)


def _label(kind: str) -> str:
    spec = OBSERVATIONS.get(kind)
    # A served certificate is known only as what a proxy answers with.
    return spec.label if spec is not None else "Certificate"


def _reads_as(certificate: HeldCertificate) -> tuple[str, str, str]:
    """What a finding's claim says of a certificate before it is told apart."""

    return _label(certificate.kind), certificate.title, expiry_words(certificate.expires)


def _issued(_node, certificate: HeldCertificate) -> tuple[str, str]:
    return "", f"from {certificate.issuer or 'an unnamed issuer'}"


# What tells two certificates of one title apart, in the order tried: two for
# one name (a zone's edge certificate and its backup) by who issued them or
# what they serve, and one held in two places by where. Each says the words
# that lead the title and those that follow the certificate's name.
Telling = Callable[[Any, HeldCertificate], tuple[str, str]]
_TELLINGS: tuple[Telling, ...] = (
    _issued,
    lambda _node, certificate: ("", f"for {', '.join(certificate.names) or 'no name'}"),
    lambda node, _certificate: ("", f"in {node.label}"),
)


def _telling(group: list[tuple[Any, HeldCertificate]]) -> Telling:
    """The first telling that says each of ``group`` differently, else the last."""

    for telling in _TELLINGS:
        if len({telling(node, certificate) for node, certificate in group}) == len(group):
            return telling
    return _TELLINGS[-1]


def _finding(node, certificate: HeldCertificate, apart: tuple[str, str] = ("", "")) -> Finding:
    """The finding for one certificate, ``apart`` saying what tells it from
    another whose title would read the same."""

    kind, title, expires, issuer = certificate.kind, certificate.title, certificate.expires, certificate.issuer
    names = ",".join(certificate.names)
    label, _title, said = _reads_as(certificate)
    lead, tail = apart
    label = f"{lead} {lower_first(label)}" if lead else label
    day = expires.date().isoformat()
    return Finding(
        subject=node.id,
        claim=prose(label, title, tail, said),
        # One connection can hold several certificates for one name, each its
        # own matter in Notifications. The day stands for the expiry, since a key
        # holds no time stamp (display_words).
        part="|".join((kind, title, day, issuer, names)),
        # One that serves no name breaks nothing when it lapses: it is left
        # over, and the advice is to remove it, not renew it.
        crossed=IN_USE if names and near(expires, SERIOUS_DAYS, certificate.life) else NEAR,
        gist=ended(f"Serves {get_text_list(list(certificate.names), 'and')}") if names else "It serves no name.",
        evidence=(
            ("Certificate", title),
            ("Held in", node_link(node)),
            ("Expiry", expiry_phrase(expires)),
            *((("Issued by", issuer),) if issuer else ()),
            *((("Serves", ", ".join(certificate.names)),) if names else ()),
        ),
        # Its connection is only how HQ read it.
        names_itself=True,
        remedy=_renews_itself(certificate),
    )


def _renews_itself(certificate: HeldCertificate) -> Yours | None:
    """Where to look, for one its server renews; None for one HQ issues, or somebody renews."""

    by = certificate.renewed_by
    if not by or frozenset(certificate.names) in _issued_here():
        return None
    return Yours(Do(f"{by} renews this. If not, read its log.", label=f"Read {by}'s log"))


# The command that renews a certificate HQ issues. Its renewals
# (``certificate_renewal``) read it here, since that module reads this one.
RENEW = "certificate.renew"


def _renewed_here(finding: Finding, _node: object) -> str:
    """The certificate HQ issues for exactly the names its finding's
    certificate serves, the last of its part; "" where it issues none."""

    names = finding.part.rpartition("|")[2]
    return _issued_here().get(frozenset(names.split(",")), "") if names else ""


@projected
def _issued_here() -> dict[frozenset[str], str]:
    """Each certificate HQ issues, by the names it covers."""

    return {
        frozenset((resource.spec or {}).get("domains", ())): resource.key
        for resource in enabled_resources()
        if resource.kind == CERTIFICATE_KIND
    }


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        RULE,
        # Its family holds certificates still to expire and those already past.
        "Certificate near or past expiry",
        (NEAR, IN_USE),
        expiring,
        gathered=True,
        remedy=Runs(
            RENEW,
            target_of=_renewed_here,
            otherwise=Yours(Do("Renew it at its provider.", label="Renew certificate")),
        ),
        clears=f"the certificate runs more than {WARN_DAYS} out, {SHORTER}",
    ),
)
