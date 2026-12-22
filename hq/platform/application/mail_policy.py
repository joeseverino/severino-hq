"""What a domain says about its own mail, as something other than a string.

SPF and DMARC are decisions about forged mail published as TXT records, in a
notation that hides which decision was made. The grammar is declared here once,
and a form's controls, a card's sentence, the value written back and what each
choice does all derive from it. Nothing here talks to DNS: publishing a policy
is the DNS record's own use case, which knows how to reconcile a change.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.names import normalized_hostname

from .card_items import Insight
from .entity_links import entity_link
from .known_hosts import operator
from .labels import prose
from .lists import split_list
from .tone import Tone
from .ui import agreed, counted, ended, measured

DMARC_VERSION = "DMARC1"
# The label a domain's DMARC policy is published under (RFC 7489 §6.1).
DMARC_LABEL = "_dmarc."
# The label a DKIM key sits under, after its selector (RFC 6376 section-3.6.2.1).
DKIM_LABEL = "._domainkey."
SPF_VERSION = "spf1"

# RFC 7208 §4.6.4. Every `include`, `a`, `mx`, `ptr`, `exists` and `redirect`
# costs a DNS lookup, and a policy needing more than ten is not evaluated,
# receivers return permerror and the protection silently stops applying.
SPF_LOOKUP_LIMIT = 10
SPF_LOOKUP_MECHANISMS = ("include", "a", "mx", "ptr", "exists", "redirect")


@dataclass(frozen=True, slots=True)
class Choice:
    """One selectable answer, and what choosing it actually does."""

    value: str
    label: str
    consequence: str


@dataclass(frozen=True, slots=True)
class PolicyTag:
    """One field of a policy record.

    ``sentence`` renders this tag's contribution to the plain-English summary,
    so the summary and the record are two projections of one value rather than
    two descriptions maintained apart.
    """

    id: str
    label: str
    kind: str  # "choice" | "addresses" | "percent"
    help: str = ""
    default: str = ""
    choices: tuple[Choice, ...] = ()
    required: bool = False
    sentence: Any = None

    def describe(self, value: str) -> str:
        if not value or self.sentence is None:
            return ""
        return self.sentence(value)


def _policy_sentence(value: str) -> str:
    return {
        "none": "Mail that fails checks is delivered anyway, and only reported.",
        "quarantine": "Mail that fails checks is sent to spam.",
        "reject": "Mail that fails checks is rejected outright.",
    }.get(value, "")


def _subdomain_sentence(value: str) -> str:
    return {
        "none": "Subdomains are exempt: forged mail from them is delivered.",
        "quarantine": "Subdomains send failing mail to spam.",
        "reject": "Subdomains reject failing mail too.",
    }.get(value, "")


def _reports_sentence(value: str) -> str:
    count = len(_addresses(value))
    if not count:
        return ""
    return agreed(count, "Aggregate reports are sent.", f"Aggregate reports go to {count} addresses.")


def _percent_sentence(value: str) -> str:
    if value in ("", "100"):
        return ""
    return f"The policy is applied to {measured(value, '%')} of failing mail; the rest is only reported."


# Adding a tag is an entry here, not an edit to a parser, a form and a template
# that must agree.
DMARC_TAGS: tuple[PolicyTag, ...] = (
    PolicyTag(
        id="p",
        label="When a message fails the checks",
        kind="choice",
        required=True,
        default="none",
        help="What receivers should do with mail that says it is from this domain and cannot prove it.",
        choices=(
            Choice(
                "none",
                "Deliver it anyway",
                "Nothing is blocked. Use this while you read the reports and find out who legitimately sends as you.",
            ),
            Choice(
                "quarantine",
                "Send it to spam",
                "Forged mail goes to junk. A real sender you forgot to list goes to junk too.",
            ),
            Choice(
                "reject",
                "Reject it outright",
                "Forged mail is refused. A real sender you forgot to list is refused too.",
            ),
        ),
        sentence=_policy_sentence,
    ),
    PolicyTag(
        id="sp",
        label="For subdomains",
        kind="choice",
        default="",
        choices=(
            Choice("", "Same as above", "Subdomains inherit the domain's policy."),
            Choice("none", "Deliver it anyway", "Subdomains are left unprotected."),
            Choice("quarantine", "Send it to spam", "Subdomains filter failing mail."),
            Choice("reject", "Reject it outright", "Subdomains refuse failing mail."),
        ),
        sentence=_subdomain_sentence,
    ),
    PolicyTag(
        id="rua",
        label="Send aggregate reports to",
        kind="addresses",
        help="Daily summaries of who sends as this domain. Read them before tightening the policy.",
        sentence=_reports_sentence,
    ),
    PolicyTag(
        id="pct",
        label="Apply the policy to",
        kind="percent",
        default="100",
        help="Below 100%, the rest is reported but still delivered.",
        sentence=_percent_sentence,
    ),
)

DMARC_BY_ID = {tag.id: tag for tag in DMARC_TAGS}


def _addresses(value: str) -> tuple[str, ...]:
    return tuple(split_list(str(value)))


def unquote(value: str) -> str:
    """A TXT record's value without the quoting DNS carries it in."""

    text = str(value or "").strip()
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        text = text[1:-1]
    # A long TXT is published as adjacent quoted strings; joined, they are one
    # policy, and split they parse as neither.
    return text.replace('" "', "").strip()


def parse_dmarc(value: str) -> dict[str, str]:
    """A DMARC record as its tags. Unknown tags are kept, never dropped.

    Dropping one would mean an editor silently deleting a policy it did not
    happen to model: the record is the operator's, not this module's.
    """

    tags: dict[str, str] = {}
    for part in unquote(value).split(";"):
        name, _, raw = part.partition("=")
        name, raw = name.strip().lower(), raw.strip()
        if name and raw:
            tags[name] = raw
    return tags


def compose_dmarc(tags: dict[str, str]) -> str:
    """The record a set of tags publishes as.

    ``v`` leads because receivers require it first. Everything else keeps the
    declared order, then anything unrecognized, so a round trip through this
    module never reorders a tag it did not put there.
    """

    ordered: list[tuple[str, str]] = [("v", DMARC_VERSION)]
    for tag in DMARC_TAGS:
        value = str(tags.get(tag.id, "") or "").strip()
        if not value:
            continue
        if tag.default and value == tag.default and not tag.required:
            continue
        ordered.append((tag.id, value))
    for name, value in tags.items():
        if name != "v" and name not in DMARC_BY_ID and str(value).strip():
            ordered.append((name, str(value).strip()))
    return "; ".join(f"{name}={value}" for name, value in ordered)


def describe_dmarc(value: str) -> tuple[str, ...]:
    """The policy as sentences, in the order they matter."""

    tags = parse_dmarc(value)
    if tags.get("v", "").upper() != DMARC_VERSION:
        return ()
    said = []
    for tag in DMARC_TAGS:
        sentence = tag.describe(tags.get(tag.id, ""))
        if sentence:
            said.append(sentence)
    if "sp" not in tags and tags.get("p"):
        said.append("Subdomains follow the same rule.")
    if not tags.get("rua"):
        said.append("No reports are collected, so nothing shows who sends as this domain.")
    return tuple(said)


@dataclass(frozen=True, slots=True)
class SpfTerm:
    qualifier: str
    mechanism: str
    argument: str

    @property
    def costs_lookup(self) -> bool:
        return self.mechanism in SPF_LOOKUP_MECHANISMS

    @property
    def rule(self) -> str:
        """The term as an SPF record writes it."""

        prefix = "" if self.qualifier == "+" else self.qualifier
        return f"{prefix}{self.mechanism}" + (f":{self.argument}" if self.argument else "")


@dataclass(frozen=True, slots=True)
class SpfPolicy:
    terms: tuple[SpfTerm, ...] = ()
    valid: bool = True

    @property
    def senders(self) -> tuple[SpfTerm, ...]:
        """The rules that name who may send; ``all`` is what happens to everyone else."""

        return tuple(term for term in self.terms if term.mechanism != "all")

    @property
    def lookups(self) -> int:
        return sum(1 for term in self.terms if term.costs_lookup)

    @property
    def over_limit(self) -> bool:
        """Past ten lookups a receiver stops evaluating and the policy does nothing.

        Worth saying out loud: this fails silently. Nothing bounces, nothing
        warns, and the protection is simply not applied.
        """

        return self.lookups > SPF_LOOKUP_LIMIT

    @property
    def unlisted(self) -> str:
        """The qualifier that decides a sender it does not list, as published:
        its last ``all`` term's; neutral for a record with none, which is
        what a receiver concludes when nothing matches (RFC 7208, 4.7); a pass
        for no record, which stops nobody."""

        if not self.valid:
            return "+"
        return next((term.qualifier for term in reversed(self.terms) if term.mechanism == "all"), "?")

    @property
    def default_result(self) -> str:
        """What happens to mail from a sender the record does not list, said
        of every sender when it lists none."""

        who = "Mail from a sender not listed" if self.senders else "Mail from any sender"
        for term in reversed(self.terms):
            if term.mechanism == "all":
                return {
                    "-": f"{who} is rejected.",
                    "~": f"{who} is marked as a soft failure.",
                    "?": f"{who} is treated as neutral, so forgeries get through.",
                    "+": f"{who} passes, so forgeries get through.",
                }.get(term.qualifier, "")
        return "The record ends without an all term, so it says nothing about a sender it does not list."


def parse_spf(value: str) -> SpfPolicy:
    text = unquote(value)
    words = text.split()
    if not words or words[0].lower() != f"v={SPF_VERSION}":
        return SpfPolicy(valid=False)
    terms = []
    for word in words[1:]:
        qualifier = word[0] if word[:1] in "+-~?" else "+"
        body = word[1:] if word[:1] in "+-~?" else word
        mechanism, _, argument = body.partition(":")
        terms.append(SpfTerm(qualifier, mechanism.lower(), argument))
    return SpfPolicy(terms=tuple(terms))


def compose_spf(terms: tuple[SpfTerm, ...]) -> str:
    return " ".join([f"v={SPF_VERSION}", *(term.rule for term in terms)])


SPF_DEFAULTS: tuple[Choice, ...] = (
    Choice(
        "-",
        "Reject it",
        "Anyone not listed above is refused. DMARC needs this to work.",
    ),
    Choice(
        "~",
        "Mark it as suspicious",
        "A soft failure: receivers usually accept it and flag it. Useful while you are still finding senders.",
    ),
    Choice(
        "?",
        "Say nothing",
        "Says nothing about unlisted senders, so forgeries get through.",
    ),
    Choice(
        "+",
        "Allow it",
        "Every sender passes. This is the same as publishing no SPF at all.",
    ),
)


@dataclass(frozen=True, slots=True)
class MailSection:
    """One stage of a domain's mail, with the records that decide it."""

    id: str
    label: str
    question: str
    answer: str
    detail: str
    records: tuple[Any, ...] = ()
    add_type: str = ""
    # Its one record names no server, so it is read as what it says.
    null_mx: bool = False
    # Who sets its records, where a mail service does: none sets a record that
    # says the domain takes or signs no mail.
    source: str = ""


@dataclass(frozen=True, slots=True)
class MailOverview:
    """Receiving, sending, signing, enforcing: in the order mail flows."""

    zone: str
    sections: tuple[MailSection, ...]
    # The one record each policy is published as; None for none, or for more
    # than one, which receivers read as no policy at all.
    spf_record: Any = None
    dmarc_record: Any = None
    dmarc_tags: dict[str, str] = field(default_factory=dict)
    # The published SPF policy, as parsed; None for none.
    spf: SpfPolicy | None = None
    # The domain's page, where a record no section here edits is added.
    zone_url: str = ""
    # Each name in the zone with mail records of its own, the domain's first.
    names: tuple[MailName, ...] = ()

    @property
    def elsewhere(self) -> tuple[MailName, ...]:
        """The names below the domain that publish mail of their own."""

        return self.names[1:]

    def part(self, id: str) -> MailSection:
        return next(section for section in self.sections if section.id == id)

    def place(self, section: MailSection) -> str:
        """Where a stage is changed: its section on the page, or the domain's
        page for a list of records it has none of yet."""

        drawn = {
            "receiving": "#delivery" if section.records else "",
            "sending": "#senders",
            "signing": "#signing" if section.records else "",
            "enforcing": "#failed-mail",
        }
        return drawn.get(section.id) or self.zone_url

    @property
    def insights(self) -> tuple[Insight, ...]:
        """Each stage as an insight: its answer the reading, its question
        what the reading is about and a link to where it is changed. What is
        wrong with a stage is a finding about the domain (``findings.zone``)."""

        return tuple(
            Insight(
                Tone.NEUTRAL,
                section.label,
                section.question,
                section.answer,
                section.detail,
                url=self.place(section),
            )
            for section in self.sections
        )


def _is_spf(record) -> bool:
    return record.record_type == "TXT" and unquote(record.content).lower().startswith(f"v={SPF_VERSION}")


def _is_dmarc(record) -> bool:
    return record.record_type == "TXT" and normalized_hostname(record.name).startswith(DMARC_LABEL)


def _is_dkim(record) -> bool:
    return DKIM_LABEL in normalized_hostname(record.name)


@dataclass(frozen=True, slots=True)
class MailName:
    """The mail records one name publishes: who receives for it, who may send
    as it, what signs for it and what it asks of mail failing them."""

    name: str
    mx: tuple[Any, ...] = ()
    spf: tuple[Any, ...] = ()
    dkim: tuple[Any, ...] = ()
    dmarc: tuple[Any, ...] = ()

    @property
    def records(self) -> tuple[Any, ...]:
        return (*self.mx, *self.spf, *self.dkim, *self.dmarc)


def _governs(record) -> tuple[str, str]:
    """The name a mail record speaks for, and which of its records it is;
    blank for a record that is not mail's."""

    name = normalized_hostname(record.name)
    if record.record_type == "MX":
        return name, "mx"
    if _is_spf(record):
        return name, "spf"
    if _is_dmarc(record):
        return name.removeprefix(DMARC_LABEL), "dmarc"
    if _is_dkim(record):
        return name.partition(DKIM_LABEL)[2], "dkim"
    return "", ""


def mail_names(zone) -> tuple[MailName, ...]:
    """Each name in the zone that has mail records, the zone's own first.

    A record speaks only for the name it governs: MX and SPF their own,
    DMARC the name under ``_dmarc``, DKIM the one under its selector's
    ``_domainkey``. So a subdomain's mail is never the domain's.
    """

    own = normalized_hostname(zone.zone)
    found: dict[str, dict[str, list[Any]]] = {own: defaultdict(list)}
    for record in zone.records:
        name, part = _governs(record)
        if part:
            found.setdefault(name, defaultdict(list))[part].append(record)
    return tuple(
        MailName(
            name,
            mx=tuple(sorted(parts["mx"], key=lambda r: r.priority if r.priority is not None else 0)),
            spf=tuple(parts["spf"]),
            dkim=tuple(sorted(parts["dkim"], key=lambda r: r.name)),
            dmarc=tuple(parts["dmarc"]),
        )
        for name, parts in sorted(found.items(), key=lambda item: (item[0] != own, item[0]))
    )


def _one(records: tuple[Any, ...]) -> Any:
    """A name's policy record: its only one. Two are no policy (RFC 7208
    §4.5, RFC 7489 §6.6.3)."""

    return records[0] if len(records) == 1 else None


def _several(records: tuple[Any, ...], kind: str) -> str:
    return f"{counted(len(records), f'{kind} record', f'{kind} records')}, so receivers apply none of them."


def is_null_mx(mx: tuple[Any, ...]) -> bool:
    """One MX naming the root (RFC 7505): the domain says it takes no mail."""

    return len(mx) == 1 and mx[0].content.strip() in {".", ""}


def _senders(spf: SpfPolicy) -> str:
    return counted(len(spf.senders), "rule") if spf.senders else "Nobody"


def _receiving(mx: tuple[Any, ...]) -> MailSection:
    null_mx = is_null_mx(mx)
    if null_mx:
        answer = "None, on purpose"
        detail = "A null MX tells senders at once that this domain takes no mail."
    elif mx:
        # Who has the mailbox, each operator once: the servers are the section's records.
        answer = get_text_list(list(dict.fromkeys(operator(r.content) for r in mx)), "and")
        detail = f"{counted(len(mx), 'mail server', 'mail servers')}, tried in priority order."
    else:
        answer = "Nobody"
        detail = "No MX record, so mail sent to this domain is not delivered anywhere."
    return MailSection(
        id="receiving",
        label="Receiving",
        question="Who accepts mail for this domain?",
        answer=answer,
        detail=detail,
        records=mx,
        add_type="MX",
        null_mx=null_mx,
        source="" if null_mx else "Set by your mail service. Change these only when switching to another.",
    )


def _revoked(record) -> bool:
    """A DKIM record whose key is empty (RFC 6376 3.6.1): no signature under
    its selector verifies."""

    if record.record_type != "TXT":
        return False
    tags = (part.partition("=") for part in unquote(record.content).split(";"))
    return any(name.strip().lower() == "p" and not value.strip() for name, _, value in tags)


def _signing(dkim: tuple[Any, ...]) -> tuple[str, str]:
    """What signs this domain's mail, as the card's answer and its sentence:
    the keys by the selector each is published under."""

    keys = [record for record in dkim if not _revoked(record)]
    if keys:
        selectors = ", ".join(record.name.split("._domainkey.", 1)[0] for record in keys)
        return counted(len(keys), "key"), ended(
            f"Mail sent from this domain is signed with the {agreed(len(keys), 'key')} {selectors}"
        )
    if dkim:
        return (
            "Nothing, on purpose",
            "The DKIM record publishes an empty key, so no signature claiming this domain verifies.",
        )
    return "Nothing", "No DKIM record, so nothing signs mail from this domain."


def mail_overview(zone) -> MailOverview:
    """Everything that decides this domain's mail, assembled once.

    Four records that are read separately and only make sense together: who
    receives, who may send, what signs, and what happens when a message proves
    none of it. Each section says what it answers, so a gap reads as a missing
    answer rather than a missing record.
    """

    names = mail_names(zone)
    own = names[0]
    spf_record, dmarc_record = _one(own.spf), _one(own.dmarc)
    spf = parse_spf(spf_record.content) if spf_record else None
    dmarc_value = dmarc_record.content if dmarc_record else ""
    dmarc_tags = parse_dmarc(dmarc_value) if dmarc_record else {}
    policy = dmarc_tags.get("p", "")
    signers, signing = _signing(own.dkim)

    sections = (
        _receiving(own.mx),
        MailSection(
            id="sending",
            label="Sending",
            question="Who is allowed to send as this domain?",
            answer=_senders(spf) if spf and spf.valid else "Anyone",
            detail=(
                spf.default_result
                if spf and spf.valid
                else _several(own.spf, "SPF")
                if own.spf and not spf
                else "No SPF record. Nothing states who may send as this domain."
            ),
            records=own.spf,
            add_type="TXT",
        ),
        MailSection(
            id="signing",
            label="Signing",
            question="What proves a message really came from here?",
            answer=signers,
            detail=signing,
            records=own.dkim,
            source=(
                "Issued by your mail service, which also rotates the keys. HQ publishes the records."
                if any(not _revoked(record) for record in own.dkim)
                else ""
            ),
            add_type="CNAME",
        ),
        MailSection(
            id="enforcing",
            label="Enforcing",
            question="What happens to mail that fails these checks?",
            answer={
                "reject": "Rejected",
                "quarantine": "Sent to spam",
                "none": "Delivered anyway",
            }.get(policy, "Nothing"),
            detail=(
                prose(*describe_dmarc(dmarc_value))
                if dmarc_record
                else _several(own.dmarc, "DMARC")
                if own.dmarc
                else "No DMARC record. Anyone can send mail claiming to be this "
                "domain and receivers have no instruction to refuse it."
            ),
            records=own.dmarc,
            add_type="TXT",
        ),
    )
    return MailOverview(
        zone=zone.zone,
        sections=sections,
        spf_record=spf_record,
        dmarc_record=dmarc_record,
        dmarc_tags=dmarc_tags,
        spf=spf,
        zone_url=entity_link("zone", zone.zone).url,
        names=names,
    )
