"""Web → Domains: what each domain publishes, and how to change it.

Separate from the infrastructure views on purpose. The registry answers "which
declaration is wrong"; this answers "what does this domain say", which is the
question an operator actually arrives with and the one no per-resource page can
answer. Both read the same declarations: there is no second store and no
second truth, only a second way of slicing the first.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cached_property, partial
from typing import override

from django.http import Http404
from django.shortcuts import redirect
from django.utils.text import slugify
from django.views.generic import FormView, TemplateView

from hq.domains.control_plane.forms import MailFailuresForm, MailPolicyForm, MailSendersForm
from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.action_links import Press
from hq.platform.application.card_items import Answer
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import EntityLink, entity_link, page_url
from hq.platform.application.findings.zone import MAIL_CARD
from hq.platform.application.infrastructure import suggest_key
from hq.platform.application.inventory import inventory_state, sweeps_read
from hq.platform.application.labels import Listed
from hq.platform.application.linked import Linked
from hq.platform.application.mail_policy import is_null_mx, mail_overview, parse_spf
from hq.platform.application.moments import Span
from hq.platform.application.page_body import Band, Choice, Empty, Form, Notice, Problems, Section, Switch
from hq.platform.application.page_relations import relations
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.pins import DOMAIN, PIN, pinned
from hq.platform.application.problems import About, problems_of
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.references import Kind, referenced_by
from hq.platform.application.related import related
from hq.platform.application.relationships import relationships_for
from hq.platform.application.resource_capabilities import (
    CREATE_CAPABILITY,
    MAIL_POLICY,
    REMOVAL_CAPABILITY,
    UPDATE_CAPABILITY,
    Offered,
    declaration_actions,
    public_dns_enabled,
)
from hq.platform.application.resources import every_item
from hq.platform.application.security import web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Group, Piece, Region, Row, Said
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.ui import counted
from hq.platform.application.zones import ADOPT_ZONE, RECORD_KIND, ZoneRecord, find_zone, zone_catalog
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress


def _records_lede(domain) -> str:
    """Where this domain's records stand, as a clause beside the heading.

    Unmanaged records are not a backlog: a declared domain takes on its records
    with it, so anything left is new at the provider since, and the next read
    takes it on.
    """

    records = domain["records"]
    if not domain["declaration"]:
        return f"{counted(len(records), 'record')}, none managed by HQ"
    managed = sum(1 for record in records if record["declaration"])
    new = sum(
        1 for record in records if not record["declaration"] and record["manageable"] and not record["observed_only"]
    )
    if not new:
        return f"{counted(managed, 'record')}, all managed by HQ"
    return f"{counted(managed, 'record')} managed by HQ, {new} new"


def _page_relationships(domain, relationships):
    """What a domain relates to, as its own page says it: each thing once.

    The cards at the head of the page already name the domain's services, so
    a relation whose every end is linked from a card is not said again. The
    connections the domain is read with are how HQ knows, not something the
    domain relates to, and are named apart, after the relations. The readings
    as they arrived are for the topology view, which the section links to.
    """

    carded = {
        url
        for insight in domain["insights"]
        for url in (
            *(each["url"] for each in insight["rows"]),
            *(link["url"] for group in insight["links"] for link in group["links"]),
        )
        if url
    }
    kept, read_with = [], []
    for group in relationships.groups:
        ends = [item.entity for item in group.items]
        if ends and all(end.kind == "connection" for end in ends):
            read_with.extend(ends)
        elif not (carded and all(end.url in carded for end in ends)):
            kept.append(group)
    return replace(relationships, groups=tuple(kept), readouts=()), tuple(read_with)


def _insight_facts(domain, principal) -> tuple[Fact, ...]:
    """Each insight as a fact, the open problems of its card leading its
    answer, each in its tone, so a card never reads as calm over a problem it holds."""

    zone = entity_link("zone", domain["name"]).url
    shown = []
    for insight in domain["insights"]:
        problems = problems_of(About(urls=(zone,), cards=(insight["card"],)), principal) if insight["card"] else ()
        value = Listed(*insight["value"]) if isinstance(insight["value"], list) else insight["value"]
        said: Said
        if problems:
            said = Answer.of(value, *(Phrase(item["claim"], item["status"]) for item in problems))
        else:
            opens = {"modal-open": f"zone-{slugify(insight['label'])}"} if insight["rows"] else {}
            said = Cell(str(value), data=opens)
        served = (
            Listed(group["label"], Listed(*(EntityLink(**link) for link in group["links"])), join="spaced")
            for group in insight["links"]
        )
        beneath = (insight["detail"], *served, Cell(insight["note"], title=insight["note_title"]))
        shown.append(Fact(insight["label"], said, beneath, url=insight["url"]))
    return tuple(shown)


class ZoneIndexView(PageMixin, TemplateView):
    """Straight to a domain when there is one to go to.

    A list page is a stop on the way to the page an operator actually wanted;
    the domain tabs already switch between them, so listing them again is a
    click that teaches nothing. Which domain this lands on is the operator's
    to decide: the catalog puts pinned domains first, so starring one makes
    it the one this opens.
    """

    page_title = "Domains"
    page_reads = ("cloudflare.zone",)

    @cached_property
    def zones(self):
        return zone_catalog(pinned=pinned(self.request.user, DOMAIN))

    @override
    def get(self, request, *args, **kwargs):
        managed = next((zone for zone in self.zones if zone.managed), None)
        return redirect(page_url(Kind.ZONE, managed.zone)) if managed else super().get(request, *args, **kwargs)

    @override
    def get_page_lede(self):
        if not self.zones:
            return ""
        return "HQ can see these domains at Cloudflare and manages none of them yet. Managing one changes nothing at Cloudflare."

    @override
    def body(self):
        facts = tuple(
            Fact(
                zone.zone,
                Linked(counted(len(zone.records), "record"), zone.url),
                "Read only" if zone.observed_only and not zone.adopt else (),
                press=zone.adopt,
            )
            for zone in self.zones
        )
        return (
            Section("Domains at Cloudflare", Band(facts)) if facts else Empty("No domains yet."),
            sweeps_read(sweep for sweep in inventory_state() if sweep["kind"] in self.page_reads),
        )


class ZoneMailView(PageMixin, CapabilityCommandMixin, FormView):
    """Everything that decides a domain's mail, on one page.

    Four records read separately mean nothing and read together are a policy:
    who receives, who may send, what signs, and what happens when a message
    proves none of it. The page is ordered the way mail actually flows. A post
    publishes one section's policy, composed from its choices rather than typed
    as a string.
    """

    submits = UPDATE_CAPABILITY
    runs = ((UPDATE_CAPABILITY, MAIL_POLICY),)
    success_url_name = "zones:mail"

    @cached_property
    def zone(self):
        found = find_zone(self.kwargs["zone"])
        if found is None:
            raise Http404("No such domain.")
        return found

    @cached_property
    def overview(self):
        return mail_overview(self.zone)

    @cached_property
    def section(self) -> str:
        sent = self.request.POST.get("section")
        return sent if sent in _SECTIONS else MailFailuresForm.SECTION

    @cached_property
    def policies(self) -> dict[str, Policy]:
        """Each section's form and the record it publishes, the one posted drawn as it was sent."""

        sent = self.request.POST if self.request.method == "POST" else None
        return {
            section: _policy(section, self.overview, sent if section == self.section else None) for section in _SECTIONS
        }

    @override
    def get_form(self, form_class=None):
        return self.policies[self.section].form

    @override
    def form_valid(self, form):
        refusal = self.policies[self.section].refusal
        if refusal:
            form.add_error(None, refusal)
            return self.form_invalid(form)
        return super().form_valid(form)

    @override
    def capability(self, form):
        return UPDATE_CAPABILITY if self.policies[self.section].resource else CREATE_CAPABILITY

    @override
    def target(self):
        resource = self.policies[self.section].resource
        return resource.key if resource else None

    @override
    def payload(self, form):
        resource = self.policies[self.section].resource
        content = f'"{form.published()}"'
        if resource is None:
            name = self.zone.zone
            spec = {"zone": name, "name": form.record_name(name), "record_type": "TXT", "content": content}
            return {"key": suggest_key(RECORD_KIND, spec), "kind": RECORD_KIND, "spec": spec}
        return {
            "key": resource.key,
            "kind": resource.kind,
            "spec": {**resource.spec, "content": content},
            "enabled": resource.enabled,
        }

    @override
    def get_page_title(self):
        return f"Email for {self.zone.zone}"

    @override
    def get_page_trail(self):
        return ((self.zone.zone, self.zone.url),)

    @override
    def problems(self):
        return problems_of(About(urls=(self.zone.url,), cards=(MAIL_CARD,)), web_principal(self.request.user))

    @override
    def body(self):
        """Where each stage stands, in the order mail flows, then what decides
        it: a form for each policy, since each publishes a record of its own,
        and the records its mail service dictates, here to be corrected."""

        mail = self.overview
        published = mail.dmarc_record
        return (
            Section(
                "Mail",
                Band(
                    tuple(
                        Fact(each.label, each.answer, (each.question, each.detail), url=mail.place(each))
                        for each in mail.sections
                    )
                ),
            ),
            Section("Senders (SPF)", self._form(MailSendersForm), id="senders"),
            Section(
                "Failed mail (DMARC)",
                (
                    (Fact("Publishes as", Code(published.content)),) if published else (),
                    self._form(MailFailuresForm),
                ),
                id="failed-mail",
            ),
            *(
                Section(heading, (self._records(heading, stage.records), Cell(stage.source, muted=True)), id=anchor)
                for heading, stage, anchor in (
                    ("Delivery (MX)", mail.part("receiving"), "delivery"),
                    ("Signing (DKIM)", mail.part("signing"), "signing"),
                )
                if stage.records
            ),
            # A subdomain with mail of its own decides nothing for this domain.
            *(
                Section(heading := f"Email for {other.name}", self._records(heading, other.records, typed=True))
                for other in mail.elsewhere
            ),
        )

    def _form(self, policy: type[MailPolicyForm]) -> Form:
        form = self.policies[policy.SECTION].form
        return Form(form, form.verb, note=form.note)

    def _records(self, heading: str, records: tuple[ZoneRecord, ...], *, typed: bool = False) -> DataTable:
        """The records themselves, each its name and what it says, edited from its row."""

        here = self.request.get_full_path()
        return short_list(
            heading,
            (
                Row(
                    (
                        Cell(record.name, readout=True).beside(
                            record.record_type if typed else None,
                            "Null MX: this domain receives no mail"
                            if is_null_mx(records)
                            else Cell(record.content, readout=True, muted=True),
                        ),
                        Cell("" if record.priority is None or is_null_mx(records) else f"Priority {record.priority}"),
                        Cell() if record.managed else Cell.toned("Not managed", Tone.ATTENTION),
                    ),
                    actions=(edit,) if record.managed and (edit := record.edit(here)) else (),
                )
                for record in records
            ),
        )


_SECTIONS = (MailSendersForm.SECTION, MailFailuresForm.SECTION)


@dataclass(frozen=True, slots=True)
class Policy:
    """One section's form, the records of its kind the domain publishes, and
    the declaration of the one a save rewrites; none for a domain without one."""

    form: MailPolicyForm
    published: tuple[ZoneRecord, ...]
    resource: ManagedResource | None

    @property
    def refusal(self) -> str:
        """Why a save is refused: the domain holds the record and HQ declares
        none of it, or holds several, so a save has nothing to rewrite and
        creating one would publish another."""

        record = self.form.record
        if len(self.published) > 1:
            return f"This domain publishes {counted(len(self.published), f'{record} record', f'{record} records')}."
        if self.published and self.resource is None:
            return f"HQ does not manage a {record} record for this domain."
        return ""


def _policy(section: str, overview, data=None) -> Policy:
    """One policy's form, drawn from the record it publishes, and that record."""

    form: Callable[..., MailPolicyForm]
    if section == MailSendersForm.SECTION:
        published, record = overview.part("sending").records, overview.spf_record
        form = partial(MailSendersForm, policy=overview.spf or parse_spf(""))
    else:
        published, record = overview.part("enforcing").records, overview.dmarc_record
        form = partial(MailFailuresForm, tags=overview.dmarc_tags)
    resource = (
        ManagedResource.objects.filter(key=record.resource_key).first() if record and record.resource_key else None
    )
    initial = {"expected_updated_at": resource.updated_at.isoformat()} if resource else {}
    return Policy(form(data, initial=initial), published, resource)


class ZonePinView(CommandPress):
    """Star a domain so it sorts first, for this operator only."""

    submits = PIN
    fixed = frozendict({"kind": DOMAIN})
    success_url_name = "zones:index"


def _pin_action(name: str, pinned: bool) -> PageAction | None:
    """Star a domain from its own head.

    Starring decides which domain `/domains/` opens: the catalog sorts pinned
    first, and that page goes to the first managed domain.
    """

    return PageAction.of(Press(PIN, name, variant="off" if pinned else "on"))


class ZoneDetailView(RecordPageMixin, TemplateView):
    """One domain: every record in it, and what the zone currently says."""

    resource = "domains"
    url_kwarg = "zone"

    @cached_property
    def pins(self) -> frozenset[str]:
        return pinned(self.request.user, DOMAIN)

    @override
    def get_page_actions(self):
        name = self.record["name"]
        key = self.record["declaration"]
        declared = ManagedResource.objects.filter(key=key).first() if key else None
        return (_pin_action(name, name in self.pins), *declaration_actions(declared))

    @override
    def body(self):
        """What stands in its way, what is known of it, its records, then what it relates to."""

        domain, reader, here = self.record, web_principal(self.request.user), self.request.get_full_path()
        name, declared = domain["name"], domain["declaration"]
        # A page full of buttons that always fail is worse than one that says so once.
        writes = public_dns_enabled()
        found, read_with = _page_relationships(domain, relationships_for(Kind.ZONE.of(name), principal=reader))
        rows = [(record, _record_actions(record, here)) for record in domain["records"]]
        return (
            self._domains(),
            Problems(),
            None
            if writes
            else Notice("Read-only records", "Public DNS changes are off in HQ's settings.", tone="info"),
            None if declared else self._undeclared(),
            Section(name, Band(_insight_facts(domain, reader)), id="overview"),
            *(
                Piece(
                    Partial.MODAL,
                    {
                        "id": f"zone-{slugify(insight['label'])}",
                        "title": insight["label"],
                        "lede": insight["detail"],
                        "bodies": (
                            short_list(
                                insight["label"],
                                (
                                    (Cell(each["title"], each["url"]).beside(Phrase(each["badge"], each["status"])),)
                                    for each in insight["rows"]
                                ),
                            ),
                        ),
                    },
                    insight["label"],
                )
                for insight in domain["insights"]
                if insight["rows"]
            ),
            Section(
                "Records",
                records_table(
                    [(record, actions) for record, actions in rows if not record["secondary"]],
                    [(record, actions) for record, actions in rows if record["secondary"]],
                    managed=bool(declared),
                )
                if rows
                else Cell("No records.", muted=True),
                lede=_records_lede(domain),
                aside=_records_read(),
                # Records already published are taken on by HQ's own read of a managed domain.
                presses=(
                    PageAction.of(
                        Press(
                            CREATE_CAPABILITY,
                            given={"kind": RECORD_KIND, "zone": name},
                            variant=RECORD_KIND,
                            intent="Add record",
                        ),
                        primary=True,
                    )
                    if declared and writes
                    else None,
                ),
            ),
            *relations(found, read_with=read_with),
            *related(*referenced_by("zone", name, principal=reader)),
        )

    def _domains(self) -> Switch | None:
        """Every domain, pinned first as the catalog sorts them, so an
        undeclared one is reached without going back to a list to find it."""

        every = every_item("domains", principal=web_principal(self.request.user), fields=["name", "url", "declaration"])
        if len(every) < 2:
            return None
        zones = sorted(every, key=lambda each: (each["name"] not in self.pins, each["name"]))
        return Switch(
            "Domains",
            tuple(
                Choice(
                    each["name"],
                    each["url"],
                    each["name"] == self.record["name"],
                    mark="★" if each["name"] in self.pins else "",
                    note="" if each["declaration"] else "not managed",
                )
                for each in zones
            ),
        )

    def _undeclared(self) -> Notice:
        """Why nothing on it can be changed here, and the press that takes it on where one may."""

        token = self.record["adoption"]
        adopt = (
            PageAction.of(Press(ADOPT_ZONE, self.record["name"], sends={"token": token}), primary=True)
            if token
            else None
        )
        held = "Its connection's credential is read-only." if not adopt and self.record["observed_only"] else ""
        return Notice("Read-only", held, (adopt,))


def _records_read() -> Said:
    """How old the records' reading is, or why there is none."""

    for swept in inventory_state():
        if swept["kind"] == RECORD_KIND:
            return (
                Cell.reading(reading=swept["age"]) if swept["read"] else Cell(swept["state_label"], title=swept["tip"])
            )
    return None


# The fold the policy and verification records start in.
_POLICY_FOLD = "zone-policy-records"


def records_table(
    routing: Sequence[tuple[Mapping, tuple[PageAction, ...]]],
    policy: Sequence[tuple[Mapping, tuple[PageAction, ...]]],
    *,
    managed: bool,
) -> DataTable:
    """A zone's DNS records as one table: those that send traffic somewhere,
    then the policy and verification records folded away under their own
    group, both sharing one set of columns. A state is said only where it is
    not healthy, and a TTL only where it was set: 1 leaves it to the DNS
    service, so a zone where every record does has no TTL column. Where the
    Value column has left, a record that shares its name and type with another
    says its value under its name. Unmanaged, a zone offers no State or row
    actions."""

    ttl_set = any(record["ttl"] != 1 for record, _actions in (*routing, *policy))
    columns = (
        Field("Name", kind="identifier"),
        Field("Type", kind="identifier", css="key-col"),
        Field("Value", kind="identifier", drop=4),
        *((Field("TTL", kind="status", drop=3),) if ttl_set else ()),
        *((Field("State", kind="status"),) if managed else ()),
    )

    def rows(found, folded=""):
        return tuple(
            Row(
                _record_cells(record, ttl_set=ttl_set, managed=managed),
                actions=actions if managed else (),
                folded=folded,
            )
            for record, actions in found
        )

    region: Region = {"empty": "No records."}
    if not policy:
        return DataTable("Records", columns, rows(routing), region=region)
    return DataTable(
        "Records",
        columns,
        groups=(
            *((Group("Routing records", rows(routing)),) if routing else ()),
            Group("Policy records", rows(policy, _POLICY_FOLD), folds=_POLICY_FOLD),
        ),
        region=region,
    )


def _record_cells(record: Mapping, *, ttl_set: bool, managed: bool) -> tuple[Cell, ...]:
    summary = record.get("summary")
    name = Cell.of(entity_link("service", record["service"])) if record.get("service") else Cell(record["name"])
    proxied = Listed(Cell.toned("Proxied", "neutral") if record.get("proxied") else None, join="spaced")
    return (
        replace(name, lines=(Cell(summary, muted=True, role="data", shows="narrow"),) if summary else ()),
        Cell(record["record_type"], readout=True),
        Cell(Code(record["value"]), readout=True, parts=proxied),
        *((Cell(Span(timedelta(seconds=record["ttl"])) if record["ttl"] != 1 else ""),) if ttl_set else ()),
        *((_record_state(record),) if managed else ()),
    )


def _record_state(record: Mapping) -> Cell:
    """A type HQ does not model is still a real record in the zone, so it is
    shown, and said to be outside HQ's reach, rather than labeled New."""

    if not record.get("manageable"):
        return Cell.toned(record["record_type"], Tone.NEUTRAL)
    if not record.get("declaration"):
        return Cell.toned("New", "attention")
    health = record["health"]
    return Cell.toned(health["label"], health["state"]) if health["state"] != "healthy" else Cell()


def _record_actions(record, here: str) -> tuple[PageAction, ...]:
    """What a record's declaration offers from its row: Edit, which comes back
    to this page, and Remove."""

    key = record["declaration"]
    offered = (
        Offered(edits=record["edits"]).edit(key, next=here),
        PageAction.of(Press(REMOVAL_CAPABILITY, key)) if record["removes"] else None,
    )
    return tuple(filter(None, offered))


class ZoneAdoptView(CommandPress):
    """Take on a domain and everything published in it, exactly as it is.

    One action: declaring the domain is the decision. The records another
    system owns are the exception, and HQ settles that itself: an ACME challenge is working material HQ makes and
    clears up inside an issuance, not desired state, so it is never adopted
    and never listed: see ``zones.EPHEMERAL_PREFIXES``.
    """

    submits = ADOPT_ZONE
    success_url_name = "zones:detail"
