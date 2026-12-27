"""Findings about a domain: what its records or its posture leave wrong.

Each is about the domain itself (``zone:`` and its name), so its own page
draws it with what to change, and the domain's cards state facts only. A
finding about something in the domain (a service's setup, the connection that
reads it) is that thing's own rule's.
"""

from datetime import UTC
from typing import TYPE_CHECKING

from django.utils.text import get_text_list

from hq.domains.control_plane.consoles import cloudflare_zone
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.platform.application.routes import reverse

from ..absence import UNREPORTED
from ..action_links import Press
from ..display_words import Code
from ..entity_links import entity_link
from ..expiry import days_until
from ..labels import say
from ..mail_policy import SPF_LOOKUP_LIMIT, mail_overview
from ..moments import expiry_words, when_day
from ..references import Kind
from ..resource_capabilities import CREATE_CAPABILITY, MAIL_POLICY, UPDATE_CAPABILITY
from ..thresholds import Threshold
from ..tone import Tone
from ..ui import counted, ended
from .model import Finding, FindingEstate, FindingRule, Level, opens, parse_stamp
from .steps import Do, Fix, Outside, Runs, Yours
lazy from ..zone_insights import caa_issuers, covering, stronger_postures, tls_named, zone_postures
lazy from ..zones import RECORD_KIND, find_zone, zone_catalog

if TYPE_CHECKING:
    from ..topology_model import TopologyRecord
    from ..workflow_contracts import ActionLink
    from ..zones import Zone

ACME_LEFT_OVER = "acme-challenge-left-over"
CAA_REFUSES_RENEWAL = "caa-refuses-renewal"
TLS_WEAKER = "encryption-weaker-than-elsewhere"
SPF_OVER_LIMIT = "spf-over-lookup-limit"
DMARC_NOT_ENFORCING = "dmarc-not-enforcing"

# The authority HQ's own certificate provider issues from, as a CAA record
# names it: that provider's summary says "Let's Encrypt" as prose.
MANAGED_ISSUER = "letsencrypt.org"

# The cards of a domain's pages that draw a rule about it: its mail's, on its
# page and its Email page, its TLS and certificates', and its registration's.
MAIL_CARD = "mail"
SECURITY_CARD = "security"
REGISTRATION_CARD = "registration"


def _zones(estate: FindingEstate) -> tuple:
    """The domains the estate holds, read only where it holds one: an estate
    with no domain buys no query to learn it."""

    named = {node.label for node in estate.nodes() if node.kind == "zone"}
    return tuple(zone for zone in zone_catalog() if zone.zone in named) if named else ()


def _left_over(estate: FindingEstate) -> tuple[Finding, ...]:
    """Challenge records that outlived the issuance they existed for."""

    found = []
    for zone in _zones(estate):
        stale = sorted({record.name for record in zone.left_over})
        if not stale:
            continue
        found.append(
            Finding(
                subject=Kind.ZONE.of(zone.zone),
                claim=f"{counted(len(stale), 'left-over ACME challenge', 'left-over ACME challenges')}",
                gist=ended(
                    get_text_list(
                        [*stale[:2], *([counted(len(stale) - 2, "more", "more")] if len(stale) > 2 else [])], "and"
                    )
                ),
                evidence=tuple(("Record", Code(name)) for name in stale),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _permitting(zone: Zone) -> Fix | Do:
    """The CAA record that lets HQ renew in ``zone``: its form filled, for its
    operator to save, on a domain HQ manages; else the record to add by hand."""

    value = f'0 issue "{MANAGED_ISSUER}"'
    if zone.managed:
        filled = {"kind": RECORD_KIND, "zone": zone.zone, "name": zone.zone, "record_type": "CAA", "content": value}
        return Press(CREATE_CAPABILITY, given=filled, intent="Add CAA record")
    return Do(ended(f"Add this CAA record to {zone.zone}"), value=value, label="Add CAA record")


def _caa_refuses(estate: FindingEstate) -> tuple[Finding, ...]:
    """A CAA record that refuses the authority HQ renews a certificate here with.

    A security control that turns into an outage on the day of the next
    renewal: nothing at the DNS provider knows which certificates HQ renews,
    and nothing in the certificate registry knows what the zone permits.
    Only a certificate HQ issues has an authority HQ can predict.
    """

    found = []
    for zone in _zones(estate):
        permitted = caa_issuers(zone)
        renewed = [resource for resource in covering(zone) if resource.kind == CERTIFICATE_KIND]
        if not renewed or not permitted or MANAGED_ISSUER in permitted:
            continue
        certificate = entity_link("resource", renewed[0].key)
        found.append(
            Finding(
                subject=Kind.ZONE.of(zone.zone),
                claim=f"CAA records refuse {MANAGED_ISSUER}",
                gist=ended(f"Permits {get_text_list(sorted(permitted), 'and')}"),
                evidence=(
                    ("Permits", ", ".join(sorted(permitted))),
                    *(("Renewed by HQ", entity_link("resource", resource.key)) for resource in renewed),
                ),
                steps=(_permitting(zone),),
                primary=opens("Open certificate", certificate.url),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _said(found: dict) -> str:
    """A posture's mode and minimum version, as Cloudflare's settings name them."""

    minimum = found.get("min_tls_version")
    return f"{tls_named(found)}, TLS {minimum}" if minimum else tls_named(found)


def _weaker(estate: FindingEstate) -> tuple[Finding, ...]:
    """A domain answering with a weaker TLS posture than another domain here.

    The weaker one is the easier way in, and the stronger one shows the
    posture the estate already holds itself to.
    """

    if not any(node.kind == "zone" for node in estate.nodes()):
        return ()
    postures = zone_postures()
    found = []
    for name, mine in sorted(postures.items()):
        stronger = stronger_postures(name, postures)
        if not stronger:
            continue
        _rank, best, target = max(stronger, key=lambda each: each[0])
        found.append(
            Finding(
                subject=Kind.ZONE.of(name),
                claim=f"Accepts weaker TLS than {best}",
                gist=ended(f"{_said(mine)} here; {best} has {_said(target)}"),
                evidence=(
                    ("Posture", _said(mine)),
                    *(("Stronger on", f"{other} ({_said(posture)})") for _theirs, other, posture in stronger),
                ),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _mail_page(zone) -> str:
    return reverse("zones:mail", kwargs={"zone": zone.zone})


def _spf_over(estate: FindingEstate) -> tuple[Finding, ...]:
    """An SPF record that needs more DNS lookups than a receiver makes.

    Past the limit a receiver stops evaluating and returns an error, so the
    policy silently stops applying: nothing bounces and nothing warns.
    """

    found = []
    for zone in _zones(estate):
        spf = mail_overview(zone).spf
        if spf is None or not spf.over_limit:
            continue
        found.append(
            Finding(
                subject=Kind.ZONE.of(zone.zone),
                claim=f"SPF needs {counted(spf.lookups, 'DNS lookup', 'DNS lookups')}",
                evidence=(("Lookups", f"{spf.lookups} of {SPF_LOOKUP_LIMIT}"),),
                steps=(
                    Do(
                        f"Remove senders from the SPF record, or name their addresses in place of an include, "
                        f"until it needs {SPF_LOOKUP_LIMIT} lookups or fewer.",
                        label="Cut SPF lookups",
                    ),
                ),
                primary=opens("Open senders", f"{_mail_page(zone)}#senders"),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _dmarc_not_enforcing(estate: FindingEstate) -> tuple[Finding, ...]:
    """A DMARC record that asks receivers to deliver mail failing its checks."""

    found = []
    for zone in _zones(estate):
        mail = mail_overview(zone)
        if (policy := mail.dmarc_policy) is None or policy.value != "none":
            continue
        # The mail page writes the record itself, and only one HQ manages.
        managed = mail.dmarc_record.resource_key if mail.dmarc_record else ""
        found.append(
            Finding(
                subject=Kind.ZONE.of(zone.zone),
                evidence=(("Policy", policy.label),),
                steps=(
                    Press(
                        UPDATE_CAPABILITY,
                        managed,
                        variant=MAIL_POLICY,
                        intent="Set DMARC policy",
                        at={"zone": zone.zone},
                    ),
                )
                if managed
                else (),
                primary=opens("Open failed mail", f"{_mail_page(zone)}#failed-mail"),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _zone_named(finding: Finding, node: TopologyRecord | None) -> str:
    return node.label if node is not None else finding.subject.removeprefix(Kind.ZONE.of(""))


def _dns_records(finding: Finding, node: TopologyRecord | None) -> ActionLink:
    """The domain's DNS records at Cloudflare, where a left-over one is deleted."""

    return opens("Open its DNS records", cloudflare_zone(_zone_named(finding, node), "dns", "records"))


def _tls_settings(finding: Finding, node: TopologyRecord | None) -> ActionLink:
    """The domain's SSL/TLS settings at Cloudflare, where its posture is set."""

    return opens("Open its SSL/TLS settings", cloudflare_zone(_zone_named(finding, node), "ssl-tls"))


def _declared_zone(finding: Finding, node: TopologyRecord | None) -> str:
    """The domain's declaration, which HQ's fixes to it change; "" while undeclared."""

    zone = find_zone(_zone_named(finding, node))
    return zone.resource_key if zone is not None else ""


# Ninety days, the window a certificate gets: long enough to act on a domain
# whose renewal failed, short enough not to live in the queue.
WINDOW_DAYS = Threshold(90, "days")
SERIOUS_DAYS = Threshold(30, "days")


_SOON = Level(Tone.SERIOUS, f"a domain that will not renew lapses within {SERIOUS_DAYS}")
_WITHIN = Level(Tone.ATTENTION, f"a domain that will not renew lapses within {WINDOW_DAYS}")


def _registration_lapsing(estate: FindingEstate) -> tuple[Finding, ...]:
    """A domain that runs out and will not renew itself.

    The one fact about a domain no other credential here can see, and the only
    one that takes everything else with it: the certificate, the records and
    every name inside the zone stop with the registration, while Cloudflare
    serves that zone perfectly for a domain about to stop being yours.
    """

    found: list[Finding] = []
    for held in estate.records():
        node = held.record
        facts = dict(node.facts)
        expires = parse_stamp(facts.get("expires_at", ""))
        # Both halves are the rule. An expiry alone fires on every domain every
        # year and is a calendar; an expiry with auto-renew off is an outage
        # with a countdown. Only the registrar knows the second, which is why
        # the sweep reads it rather than RDAP, public and free but able to
        # answer only the half that means nothing on its own.
        if expires is None or facts.get("auto_renew") != "no":
            continue
        # A registrar reports a date, and a date parses naive. Compared against
        # an aware now that raises rather than answering, so the assumption is
        # made explicit here: a renewal date is a UTC day.
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        days = days_until(expires)
        if days > WINDOW_DAYS.value:
            continue
        domain = facts.get("domain", node.label)
        registrar = facts.get("registrar", "")
        found.append(
            Finding(
                # About the domain, so the domain's own page draws it.
                subject=Kind.ZONE.of(domain),
                claim=say(t"{expiry_words(expires)} and will not renew"),
                part_label=domain,
                crossed=_SOON if days <= SERIOUS_DAYS.value else _WITHIN,
                gist=ended(f"Registered at {registrar}") if registrar else "",
                evidence=(
                    ("Expires", when_day(expires)),
                    ("Auto-renew", "Off"),
                    ("Registrar", registrar or UNREPORTED.head),
                ),
                steps=(
                    Do(
                        ended(f"Renew {domain} or turn on auto-renew at {registrar or 'its registrar'}"),
                        label="Renew domain",
                    ),
                ),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        ACME_LEFT_OVER,
        "Left-over ACME challenges",
        (Level(Tone.ATTENTION, "a challenge record outlived the issuance it was made for"),),
        _left_over,
        remedy=Runs(
            "infrastructure.zone.challenges.delete",
            target_of=_declared_zone,
            otherwise=Outside(
                Do("Remove the left-over challenge records at the DNS provider.", label="Remove challenge records"),
                "HQ deletes records only in a domain it is responsible for.",
                _dns_records,
            ),
        ),
        clears="the challenge records are deleted",
        gathered=True,
        unserved_names=True,
    ),
    FindingRule(
        CAA_REFUSES_RENEWAL,
        "CAA refuses a renewal",
        (Level(Tone.ATTENTION, "a domain's CAA records refuse the authority a certificate HQ renews there needs"),),
        _caa_refuses,
        remedy=Yours(
            Do("Add a CAA record that permits the authority HQ renews with.", label="Add CAA record"),
            "HQ adds records only in a domain it manages.",
        ),
        card=SECURITY_CARD,
        clears="the CAA records permit that authority",
        gathered=True,
        unserved_names=True,
    ),
    FindingRule(
        TLS_WEAKER,
        "Weaker encryption than elsewhere",
        (Level(Tone.ATTENTION, "another domain uses stronger TLS settings"),),
        _weaker,
        remedy=Runs(
            "infrastructure.zone.tls.update",
            target_of=_declared_zone,
            otherwise=Outside(
                Do(
                    "At Cloudflare, raise the domain's TLS settings to the strongest your other domains use.",
                    label="Raise TLS settings",
                ),
                "HQ sets TLS only on a domain it is responsible for.",
                _tls_settings,
            ),
        ),
        card=SECURITY_CARD,
        clears="no other domain uses stronger TLS settings",
        gathered=True,
    ),
    FindingRule(
        SPF_OVER_LIMIT,
        "SPF over its lookup limit",
        (Level(Tone.ATTENTION, f"an SPF record needs more than {SPF_LOOKUP_LIMIT} DNS lookups"),),
        _spf_over,
        remedy=Yours(
            Do(f"Cut the SPF record to {SPF_LOOKUP_LIMIT} DNS lookups or fewer.", label="Cut SPF lookups"),
            "Which senders to keep is yours to decide.",
        ),
        card=MAIL_CARD,
        clears=f"the SPF record needs {SPF_LOOKUP_LIMIT} lookups or fewer",
        gathered=True,
        unserved_names=True,
    ),
    FindingRule(
        DMARC_NOT_ENFORCING,
        "DMARC not enforcing",
        (Level(Tone.ATTENTION, "a domain's DMARC policy delivers mail that fails it"),),
        _dmarc_not_enforcing,
        claim="DMARC delivers mail that fails it",
        remedy=Yours(
            Do(
                "Once DMARC reports show every real sender passing, set the policy to Send it to spam "
                "or Reject it outright.",
                label="Set DMARC policy",
            ),
            "When every real sender passes is yours to judge from the reports.",
        ),
        card=MAIL_CARD,
        clears="the policy quarantines or rejects failing mail",
        gathered=True,
        unserved_names=True,
    ),
    FindingRule(
        "registration-lapsing",
        "Domain registration expiring",
        (_SOON, _WITHIN),
        _registration_lapsing,
        remedy=Yours(
            Do("Renew the domain or turn on auto-renew at its registrar.", label="Renew domain"),
            "HQ cannot renew a domain.",
        ),
        clears=f"auto-renew is on, or the domain runs more than {WINDOW_DAYS} out",
        card=REGISTRATION_CARD,
        unserved_names=True,
    ),
)
