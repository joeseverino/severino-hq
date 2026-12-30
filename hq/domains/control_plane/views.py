import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views import View
from django.views.generic import TemplateView

from hq.platform.application.action_links import Press
from hq.platform.application.approval_review import check_first
from hq.platform.application.asks import AskMixin
from hq.platform.application.capabilities import capability_words, command_spec
from hq.platform.application.command_forms import CONFIRMATION, command_form_class
from hq.platform.application.conditions import DRIFTED, holding
from hq.platform.application.contracts import Effect
from hq.platform.application.display_words import Code as Verbatim
from hq.platform.application.entity_links import EntityLink, entity_link, kind_label, page_url, record_name
from hq.platform.application.freshness import reading_age
from hq.platform.application.infrastructure import removed, serialize_resource
from hq.platform.application.instances import moving, of_record, record_way, taken_by
from hq.platform.application.inventory import changed_outside, service_hostnames
from hq.platform.application.labels import Listed, field_label
from hq.platform.application.machines import Serving, served_by, supervision
from hq.platform.application.moments import moment
from hq.platform.application.outward_links import site_press
from hq.platform.application.page_body import Confirm, Filters, Notice, Problems, Readout, Section, Select
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.payload_words import value_words
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_errors import Refused
from hq.platform.application.record_pages import RecordListMixin, RecordPageMixin
from hq.platform.application.record_ways import WayHere, way_here
from hq.platform.application.references import Kind
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import refusal_response
from hq.platform.application.relationships import relationships_for
from hq.platform.application.repository_forms import app_presses
from hq.platform.application.resource_capabilities import (
    REMOVAL_CAPABILITY,
    resource_capabilities,
)
from hq.platform.application.resource_context import (
    capabilities_of,
    record_list,
    stored,
)
from hq.platform.application.resource_operations import (
    ACTION_CAPABILITY,
    READS_AGAIN,
    RESTORES,
    changes,
    history_runs,
)
from hq.platform.application.resource_refusals import RECORDS
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next, web_principal
from hq.platform.application.service_context import change_table, operation_history
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Group, Row, codes, links, quiet
from hq.platform.application.tone import Tone
from hq.platform.application.topology_model import RELATIONS
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.application.work_runs import WorkRun, run_rows
from hq.platform.core.templatetags.action_tags import POST_FORM_ID
from hq.platform.core.writes import CommandPress, attachment
lazy from hq.platform.application.certificates import certificate_expires, served
lazy from hq.platform.application.container_stop import stopping
lazy from hq.platform.application.containers.facts import declared_facts
lazy from hq.platform.application.page_relations import for_container, press_trail, record_trail, relations
lazy from hq.platform.application.paths import path_to
lazy from hq.platform.application.projection import iso
lazy from hq.platform.application.references import referenced_by
lazy from hq.platform.application.related import related

from .models import ManagedResource, OperationRequest
from .names import LEADS_TO
from .observations.portainer import CONTAINER_KIND
from .provider_adapters.tls import PublishedFact
from .provider_spec import ReadoutRow, expiry_phrase
from .providers import PROVIDERS, describe_providers, readout_rows, shown_spec
lazy from .container_views import WatchedContainer

if TYPE_CHECKING:
    from hq.platform.application.answers.managed import ManagedResourceListed
    from hq.platform.application.command_routes import Runs
    from hq.platform.application.page_body import Body
    from hq.platform.application.service_declarations import Claim
    from hq.platform.application.topology_model import RelationGroup


def _removal_reason(variant: str):
    """Why a record is removed, as its removal takes it. The confirmation
    button posts through the page's shared form (``POST_FORM_ID``), so the
    field joins that form by its ``form`` attribute."""

    form = command_form_class(command_spec(REMOVAL_CAPABILITY), fields=("reason",), variant=variant)()
    if CONFIRMATION in form.fields:
        form.fields[CONFIRMATION].label = "I understand the live record is deleted."
    form.fields["reason"].widget.attrs["form"] = POST_FORM_ID
    return form


def _json(value: Any) -> str:
    """A stored document as JSON a person can read and paste, or "" for none."""

    return json.dumps(value, indent=2, sort_keys=True, default=str) if value else ""


def _spec_rows(
    kind: str, key: str, spec: dict[str, Any], readout: Iterable[ReadoutRow] | None = None
) -> dict[str, tuple[Fact, ...]]:
    """A spec as an operator reads it before a destructive action, split the way
    the form splits it: fields by their model titles, an unset optional left out
    rather than shown as "None", and fields the provider declares routine folded.

    ``readout`` is what the record's own page draws above this, under its name:
    a field a row covers, or the name the page is titled by, is not said again.
    """

    provider = PROVIDERS[kind]
    fields = provider.spec_type.model_fields
    covered = {name for row in readout for name in row.covers} if readout is not None else set()
    titled = set(service_hostnames(kind, spec)) if readout is not None else set()
    primary: list[Fact] = []
    advanced: list[Fact] = []
    for name, value in shown_spec(kind, spec).items():
        # A reported field's setting is the fixed goal its readout already states.
        if value is None or name in provider.reported_fields or name in covered:
            continue
        label = field_label(name, fields[name].title if name in fields else None)
        rendered = value_words(value)
        # And not the thing the page is already titled. A machine's name is its
        # identifier here, so the last row left after the readout would be the
        # heading repeated inside a disclosure offering more.
        #
        # Only when they are the same string: a declaration whose name differs
        # from its filing is telling you something, and that is the case worth
        # showing.
        if rendered == key or rendered in titled:
            continue
        shown = advanced if name in provider.advanced_fields else primary
        shown.append(Fact(label, Cell(rendered, readout=True)))
    return {"primary": tuple(primary), "advanced": tuple(advanced)}


def record_verbs(row: ManagedResource, here: str) -> Iterator[PageAction | None]:
    """Each verb of a record its page offers, coming back to ``here``."""

    drifted = bool(holding(row.conditions, DRIFTED))
    # A press a step of the record's way takes is that way's, drawn in its card alone.
    way = record_way(row.kind)
    for verb in capabilities_of(row).page_verbs:
        if way is None or taken_by(ACTION_CAPABILITY[verb]) is not way:
            # Applying a record that only reports on itself reads it again.
            applied = READS_AGAIN if PROVIDERS[row.kind].reported_fields else RESTORES if drifted else ""
            yield verb_action(
                verb,
                row.key,
                origin=here,
                # What a stopped one is waiting for leads its page.
                primary=verb in ("renew", "start"),
                variant=applied if verb == "reconcile" else "",
            )


def record_copies(row: ManagedResource) -> tuple[PageAction, ...]:
    """What was done to a record and what it is, to read or to keep; its PEM where there is one."""

    key = row.key
    pem = PageAction("Download PEM", reverse("control_plane:certificate_download", args=[key]), keeps=True)
    return (
        PageAction("Audit log", with_query(reverse("core:audit_list"), {"about": key}), keeps=True),
        PageAction("Download JSON", reverse("control_plane:report_download", args=[key]), keeps=True),
        *((pem,) if (row.status or {}).get("certificate_available") else ()),
    )


def raw_data(config: str, reading: str, *beside: Section) -> Section:
    """HQ's config of a record and its last reading, where that says something the config does not."""

    held = (
        Section("HQ's config", Readout(config)),
        Section("Last reading", Readout("" if reading == config else reading)),
    )
    return Section("Raw data", (*held, *beside), folded=True)


def record_says(
    row: ManagedResource,
    title: str,
    readout: tuple[ReadoutRow, ...],
    relationships: Any,
    on: Mapping[str, EntityLink] = frozendict(),
) -> tuple[tuple[Fact, ...], Section]:
    """A record's ``readout`` under ``title``, then its other settings in a fold."""

    settings = _spec_rows(row.kind, row.key, row.spec, readout)
    shown = tuple(each for each in readout if not _titled(each, title))
    return (
        _readout_facts(shown, relationships, on, changed_outside(row)),
        Section("Other settings", (*settings["primary"], *settings["advanced"]), folded=True),
    )


def records_section(
    held: tuple[tuple[ManagedResource, Claim, str], ...], title: str, relationships: Any, request: Any
) -> Section:
    """Each record the page of a name ``title`` is the page of, with the other
    name it is for: how it stands, what may be done to it, what it is and what
    was done to it. The choice one changed outside HQ leaves is its finding's."""

    here = request.get_full_path()

    def drawn(row: ManagedResource, claim: Claim, alias: str) -> Section:
        stands = Fact("Status", Cell.toned(claim.health["label"], claim.health["state"]))
        offered, settled = capabilities_of(row).offered, claim.health["state"] in ("healthy", "drifted")
        says, others = record_says(row, alias or title, readout_rows(row), relationships)
        return Section(
            f"{kind_label(row.kind)} for {alias}" if alias else kind_label(row.kind),
            (
                (stands, *says),
                others,
                raw_data(_json(shown_spec(row.kind, row.spec)), _json(row.status)),
            ),
            presses=(offered.edit(row.key, next=here), offered.remove(row.key)),
            menu=(*(() if settled else filter(None, record_verbs(row, here))), *record_copies(row)),
        )

    done = changes(OperationRequest.objects.filter(resource__in=[row for row, _claim, _alias in held]), 12)
    history = operation_history(tuple(run_rows(done)), principal=web_principal(request.user))
    return Section(
        "Records",
        (*(drawn(*each) for each in held), *((history,) if history else ())),
        folded=True,
        counted=held,
    )


def _titled(row: ReadoutRow, title: str) -> bool:
    """Whether the page's title already says all a readout row does: its one
    value is the title, or where the title's name leads ("app at 192.0.2.10")."""

    value = row.observed or row.desired
    return bool(value) and (title == value or title.endswith(f"{LEADS_TO}{value}"))


def _readout_facts(
    readout: tuple[ReadoutRow, ...], relationships: Any, on: Mapping[str, EntityLink], changed: frozenset[str]
) -> tuple[Fact, ...]:
    """The readout as facts: what was read, else what HQ asks, each value that
    names a related entity its link, what HQ asks where a field it says was
    ``changed`` outside HQ, and the machine ``on`` names after the row it is for."""

    related = {
        said: item.entity
        for group in relationships.groups
        for item in group.items
        for said in (item.entity.label, item.entity.identity)
        if said
    }
    rows = []
    for label, desired, observed, covers in readout:
        value = str(observed or desired or "")
        said = replace(Cell.of(related[value]) if value in related else Cell(value), readout=True)
        differs = Cell.toned(f"HQ expects {desired}", Tone.SERIOUS) if desired and changed & {*covers} else None
        machine = Listed("on", on[label], join="spaced") if label in on else None
        rows.append(Fact(label, Listed(said, machine, differs, join="spaced") if value else None))
    return tuple(rows)


def _removal_rows(resource) -> dict[str, tuple[Fact, ...]]:
    """What a removal's confirmation states about the record: its settings,
    then each fact its own page states beyond them (the connection serving a
    domain), so the confirmation says all the page does."""

    rows = _spec_rows(resource.kind, resource.key, resource.spec)
    beyond = tuple(
        Fact(row.label, Cell(value, readout=True))
        for row in readout_rows(resource)
        if not row.covers and (value := row.observed or row.desired)
    )
    # What is about to go is shown exactly as stored, so every value stands in code.
    return {
        part: tuple(
            Fact(fact.label, Verbatim(fact.said.text)) for fact in (*said, *(beyond if part == "primary" else ()))
        )
        for part, said in rows.items()
    }


class _ResourcePress(PageMixin):
    """The page a press on one record is made from, once it says what it does."""

    # The view it is mixed into sets it as it dispatches.
    kwargs: dict[str, Any]
    page_trail = (("All records", reverse_lazy("control_plane:list")),)

    @cached_property
    def resource(self) -> ManagedResource:
        return get_object_or_404(ManagedResource, key=self.kwargs["key"])

    @property
    def named(self) -> str:
        return record_name(self.resource.kind, self.resource.spec, self.resource.key)

    @override
    def get_page_trail(self):
        return press_trail(self.resource, principal=web_principal(self.request.user))


class ResourceRemoveView(_ResourcePress, CommandPress):
    """Ask first, then queue removal of the record itself, with why.

    Not a row delete. What this describes lives at a provider, so dropping the
    declaration alone would leave the rewrite or DNS record in place with
    nothing in HQ pointing at it. HQ forgets its row only once a controller
    reports the provider is clear.
    """

    http_method_names: Sequence[str] = ("get", "post")
    submits = REMOVAL_CAPABILITY
    target_argument = "key"
    success_url_name = "control_plane:detail"

    @cached_property
    def capabilities(self):
        return resource_capabilities(self.resource)

    @override
    def get_page_title(self):
        return f"{self.capabilities.removal_words} {self.named}?"

    @override
    def body(self):
        resource, removal, variant = self.resource, self.capabilities.removal, self.capabilities.removal_variant
        forget, refused = removal == "forget", removal == "unavailable"
        rows = _removal_rows(resource)
        does = (
            f"{'The records in it stop being tracked too. ' if PROVIDERS[resource.kind].contains else ''}"
            "Nothing live is deleted."
            if forget
            else "The live record is deleted."
        )
        said = (
            Notice("", self.capabilities.removal_reason, tone="error") if refused else Cell(does),
            *check_first(removed(None, resource).warnings),
            rows["primary"],
            # At equal weight, defaults nobody chose crowd the rows that say what is about to go.
            Section("Other settings", rows["advanced"], folded=True),
        )
        back = resource.get_absolute_url()
        if refused:
            return (Confirm(said, None, back),)
        press = PageAction.of(Press(self.submits, resource.key, confirms=True, variant=variant), primary=forget)
        return (Confirm(said, press, back, asks=_removal_reason(variant)),)

    def went_to(self, answer):
        # Its confirmation is where it was pressed: it goes to the record, or
        # to the list once the record is forgotten.
        return reverse("control_plane:list") if "forgotten" in answer else self.refused_to()

    def refused_to(self):
        return page_url(Kind.RESOURCE, self.kwargs["key"])


class InfrastructureListView(RecordListMixin, TemplateView):
    resource = RECORDS
    records: list[ManagedResourceListed]
    fields = ("key", "kind", "name", "summary", "standing", "origin_machine", "last_observed_at")
    page_title = "All records"

    @override
    def get_page_actions(self):
        return (
            PageAction.of(Press("infrastructure.resource.create"), primary=True),
            PageAction("Services", reverse("control_plane:services")),
            PageAction("Setting reference", reverse("control_plane:providers")),
        )

    @override
    def body(self):
        """Every record under its type, the ones needing a look first, then
        what changed: a check that found what the one before it found is no row."""

        found = record_list(self.records, query=self.request.GET.get("q", ""), kind=self.request.GET.get("type", ""))
        return (
            Filters(
                clear=reverse("control_plane:list"),
                filtered=found.filtered,
                shown=found.shown,
                total=found.total,
                selects=(Select("type", found.type_choices, found.kind, "Type", "type"),),
                search="Filter by name",
                query=found.query,
                says=f"{counted(found.unsettled, 'needs attention', 'need attention')}." if found.unsettled else None,
            ),
            DataTable(
                "Records",
                RECORD_COLUMNS,
                groups=tuple(
                    Group(group.label, tuple(Row(_record_cells(row)) for row in group.rows), counted=True)
                    for group in found.groups
                ),
                region={"empty": "No records yet.", "filtered": found.filtered},
            ),
            Section(
                "Recent changes",
                change_table(
                    run_rows(changes(OperationRequest.objects.all(), 12)),
                    principal=web_principal(self.request.user),
                    evidence=False,
                ),
            ),
        )


RECORD_COLUMNS = (
    Field("Name", kind="identifier"),
    Field("Status", kind="status", css="key-col"),
    Field("Reading", kind="status", css="date-col", drop=1),
)


def _record_cells(row: dict) -> tuple[Cell, ...]:
    """A record's row: its name, what it is and the machine a proxy forwards
    to beneath; its state, and since when; and when it was last read."""

    machine = row["origin_machine"]
    standing = row["standing"]
    since = moment(standing.get("since"))
    lines = (
        *((Cell(row["summary"], muted=True, role="data"),) if row["summary"] else ()),
        *(
            (Cell("on", muted=True, parts=Listed(Cell.of(entity_link("machine", machine["name"])), join="spaced")),)
            if machine
            else ()
        ),
    )
    return (
        replace(Cell.of(entity_link("resource", row["key"], label=row["name"])), lines=lines),
        replace(
            Cell.toned(standing["label"], standing["tone"], tip=standing.get("detail", "")),
            lines=(Cell(moment=since, muted=True),) if since else (),
        ),
        Cell(piece=reading_age(at=moment(row["last_observed_at"])), muted=True),
    )


def _waits(way: WayHere) -> tuple[Fact, ...]:
    """When the step a record's way waits at settles by itself, as a fact of the record."""

    return (Fact(way.waits.title, way.waits.words or way.waits.standing.label),) if way.waits else ()


class InfrastructureDetailView(RecordPageMixin, TemplateView):
    resource = RECORDS
    visits = "resource"

    @cached_property
    def row(self) -> ManagedResource:
        """The record as stored, which what may be done to it is asked of."""

        return stored(self.record["key"])

    @cached_property
    def container(self):
        """What the sweep knows about a watched container, and nothing otherwise."""

        if self.record["kind"] != CONTAINER_KIND:
            return None

        return WatchedContainer(self.row, self.request)

    @override
    def get_page_title(self):
        return self.record["name"]

    @cached_property
    def all_relationships(self):
        """Every relation, for what the page derives from them (its home)."""

        return relationships_for(Kind.RESOURCE.of(self.record["key"]), principal=web_principal(self.request.user))

    @cached_property
    def relationships(self):
        """The relations the section shows: less what the page says elsewhere."""

        found = self.all_relationships
        if self.record["kind"] == CONTAINER_KIND:
            return for_container(found, running=self.container is not None and self.container.running is not None)
        return found

    @cached_property
    def home(self):
        return self.all_relationships.home

    @override
    def get_page_trail(self):
        return record_trail(self.all_relationships)

    @override
    def get_page_actions(self):
        row, here, container = self.row, self.request.get_full_path(), self.container
        provider, offered = PROVIDERS[row.kind], capabilities_of(row).offered
        drifted = bool(holding(row.conditions, DRIFTED))
        label = provider.console_label
        console = web_url(provider.console({**row.spec, **(row.status or {})})) if provider.console and label else ""
        keep = Press("infrastructure.resource.accept_observed", row.key, {"next": here})
        return (
            # A site several apps answer is opened from its own page.
            site_press(*(name for name in container.serves if not path_to(name).shared)) if container else None,
            PageAction(label, console, primary=not drifted) if console else None,
            # Keeping a change made outside HQ loses nothing, so it leads.
            PageAction.of(keep, primary=True) if drifted else None,
            *record_verbs(row, here),
            *(map(PageAction.of, app_presses(container.running)) if container else ()),
            offered.edit(row.key, next=here),
            offered.remove(row.key),
            *record_copies(row),
        )

    def _certificate_facts(self, way) -> tuple[Fact, ...]:
        """When it expires is its way's row while that is listed; when HQ
        renews it, the day its renewal's window opens, is said while that is to come."""

        name, held = self.record["certificate"]["certificate_name"], served(self.row)
        expires = certificate_expires(self.row)
        return (
            Fact("Name", Quoted(name) if name != self.get_page_title() else None),
            Fact("Issuer", Quoted(held.issuer) if held else "Not read yet"),
            Fact("Issued", Cell(moment=moment(held.not_before), form="day") if held and held.not_before else None),
            Fact("Expiry", None if way.listed else expiry_phrase(expires) if expires else "Not read yet"),
            Fact("Renews", Cell(moment=way.waits.until, form="day") if way.waits else None),
            Fact("Names", codes(self.record["certificate"]["domains"])),
            Fact("Not served", codes(self.record["unused_names"])),
        )

    @cached_property
    def way(self) -> WayHere:
        """Its ways (the record's own, a running container's update) and what
        moves it or asks to, said once, as their rows."""

        container, key = self.container, self.record["key"]
        state = container.state if container else None
        return way_here(
            self.request.path,
            web_principal(self.request.user),
            (of_record(self.record["kind"], key), state.flow if state is not None else None),
            problems=container.problems["page"] if container and container.problems else None,
            moving=(*(container.moving if container else ()), *moving(Kind.RESOURCE.of(key))),
        )

    @override
    def problems(self):
        return self.way.problems

    @override
    def status(self):
        """Its one state and since when, what that means in the state's own
        tone, and how old the reading is. A running container's is in its band."""

        if self.container and self.container.standing:
            return ()
        stands = self.record["standing"]
        tone, since, read_at = stands["tone"], moment(stands["since"]), moment(stands["read_at"])
        return (
            replace(
                Cell.toned(stands["label"], tone),
                name=True,
                parts=Listed(Cell(moment=since, form="since") if since else None, join="spaced"),
                data={"record-status": stands["state"]},
            ),
            Cell.toned(stands["detail"], tone, data={"record-detail": ""}) if stands["detail"] else None,
            Cell.reading(at=read_at) if read_at else None,
        )

    @cached_property
    def runs(self) -> tuple[WorkRun, ...]:
        return tuple(run for run, _operation in history_runs(self.row))

    @property
    def working(self) -> bool:
        """Whether a run on it has yet to end."""

        return any(run.live for run in self.runs)

    def _upgrade(self) -> Section | None:
        return self.container.upgrade(working=self.working) if self.container else None

    def _history(self) -> Section | None:
        """Each operation that changed something: a check that ran and found
        what the row above it found is not a row."""

        return operation_history(self.runs, principal=web_principal(self.request.user))

    regions = frozendict({"upgrade": _upgrade, "history": _history})

    @override
    def body(self):
        """What stands in its way, what it is, then what uses it, where it is
        saved and how it relates, then its raw data and its history."""

        record = self.record
        found, installs = self.relationships, RELATIONS["installs"].phrase
        # The service it belongs to is its trail's, and its title's name. Where
        # a certificate is installed is its own section, with the names checked there.
        own = (self.home.label,) if self.home and self.home.kind == "service" else ()
        # The readings joined to it are raw data beside its own, in one fold.
        related_here = replace(found.without(installs, said=own), readouts=())
        config, reading = _json(record["spec"]), _json(record["status"])
        return (
            Problems(),
            *(self.container.sections(self.home, self.region("upgrade")) if self.container else ()),
            *(self._certificate(found.group(installs)) if record["certificate"] else (self._says(),)),
            self._saved_to(),
            *relations(related_here),
            *related(*referenced_by(record["kind"], record["key"], principal=web_principal(self.request.user))),
            raw_data(
                config,
                reading,
                *(Section(label, Readout(said), folded=True) for label, said in found.readouts),
            ),
            self.region("history"),
        )

    def _says(self) -> Section | None:
        """What a record says of itself, from its provider, under its kind
        unless the page is titled by it. A running container's Upgrade and Runtime say all of it."""

        record, container, kind = self.record, self.container, self.record["kind"]
        if container and container.item:
            return None
        # A DNS record answers with an address; a proxy sends requests on.
        phrase = "Points to" if PROVIDERS[kind].answers else "Forwards to"
        # A container declares identity and nothing else, so its facts are the sweep's.
        readout = () if container else readout_rows(self.row)
        shown = tuple(row for row in readout if not _titled(row, self.get_page_title()))
        origin, provider = record.get("origin_machine"), record.get("provider_machine")
        on = {phrase: entity_link("machine", origin["name"])} if origin else {}
        # The readout row that says where it sends traffic names the machine there.
        apart = on if not any(row.label == phrase for row in shown) else {}
        # Relationships names the service it is for where it holds that relation.
        served_there = self.relationships.group(RELATIONS["served_through"].inverse) is not None
        services = () if served_there else (entity_link("service", each["hostname"]) for each in record["services"])
        settings = _spec_rows(kind, record["key"], record["spec"], readout)
        said: tuple[Body, ...] = (
            _waits(self.way),
            # The machine its provider runs on, never the one it is on.
            _line("Managed on", entity_link("machine", provider["name"]) if provider else None),
            *(_line(where, machine) for where, machine in apart.items()),
            _line("For", *services),
            declared_facts(container) if container else (),
            _readout_facts(shown, self.relationships, on, changed_outside(self.row)),
            Section("Other settings", (*settings["primary"], *settings["advanced"]), folded=True),
        )
        return Section(kind_label(kind), said)

    def _certificate(self, places: RelationGroup | None) -> tuple[Section, ...]:
        """What the certificate is, then where it is installed: each place and the names
        checked there, why it is nowhere, the places whose Caddy is not running and those the
        last check could not read."""

        checked = {
            entity_link("connection", ref).url: names for ref, names in (self.record.get("checked") or {}).items()
        }
        installed = DataTable.of(
            "Installed on",
            INSTALL_COLUMNS,
            [(item.entity, checked.get(item.entity.url, ())) for item in places.items] if places else (),
        )
        error, held = self.record["resolution_error"], served(self.row)
        missed = tuple(
            Fact(each.consumer, each.reason, each.domain) for each in (held.unreachable_consumers if held else ())
        )
        waiting = held.not_running if held else ()
        said = (
            Notice("Not installed", error)
            if error
            else Cell("" if missed or waiting else "Not installed anywhere yet.")
        )
        return (
            # Its heading tells it from the places beside it, so it is no page's title said again.
            Section("Certificate", (self._certificate_facts(self.way),)),
            Section(
                "Installed on",
                (
                    installed if installed.things else said,
                    Section("Not serving yet", tuple(Fact(name, "Caddy is not running") for name in waiting)),
                    Section("Not checked", missed),
                ),
            ),
        )

    def _saved_to(self) -> Section | None:
        """Where a certificate's facts are saved, and whether the last reconcile managed it."""

        held = served(self.row)
        facts = held.published_facts if held else ()
        if not facts:
            return None
        targets = {row.key: row for row in ManagedResource.objects.filter(key__in=[fact.target for fact in facts])}
        saved = [(fact, targets.get(fact.target)) for fact in facts]
        return Section("1Password", DataTable.of("1Password", SAVED_COLUMNS, saved))


def _line(said: str, *about: Any) -> Cell:
    """A quiet line of ``said`` and what it is about, nothing where there is none."""

    held = [each for each in about if each is not None]
    return Cell(said, muted=True, parts=Listed(Listed(*map(Cell.of, held)), join="spaced")) if held else Cell()


def _item(saved: tuple[PublishedFact, ManagedResource | None]) -> Cell:
    """The item a certificate's facts are saved to, as its target declares it
    (its item and vault, else the name it declares), linked to that target;
    the save names only the target's key, all there is once its record is gone."""

    publication, target = saved
    if target is None:
        return Cell(publication.target)
    spec = target.spec or {}
    name = str(spec.get("item") or record_name(target.kind, spec, target.key))
    vault = str(spec.get("vault") or "")
    return replace(
        Cell.of(entity_link("resource", target.key, label=name)), lines=quiet(f"in {vault}" if vault else "")
    )


def _saved(saved: tuple[PublishedFact, ManagedResource | None]) -> Cell:
    """Whether the last reconcile saved a certificate's facts to its item, and which."""

    publication = saved[0]
    if publication.detail:
        return replace(Cell.toned("Not saved", "serious"), lines=(Cell(publication.detail, muted=True),))
    if not publication.written:
        return Cell.toned("Already up to date", "good")
    fields = [
        *(("certificate", "key") if publication.material == "written" else ()),
        *(field.lower() for field in publication.fields or ()),
    ]
    return replace(Cell.toned("Saved", "good"), lines=quiet(", ".join(fields)))


# Each ``(connection, names checked there)`` a certificate is installed through.
INSTALL_COLUMNS = (
    Field("Place", kind="identifier", value=lambda place: Cell.of(place[0])),
    Field(
        "Names checked",
        kind="identifier",
        value=lambda place: links(entity_link("service", domain) for domain in place[1]),
    ),
)
SAVED_COLUMNS = (
    Field("Item", kind="identifier", value=_item),
    Field("Last saved", kind="status", value=_saved),
)


def is_destructive(verb: OperationRequest.Action) -> bool:
    """Whether a resource's verb takes something away from whoever is using it,
    as its capability declares: asked for by name on a page of its own, never
    pressed straight from a head."""

    return command_spec(ACTION_CAPABILITY[verb]).effect is Effect.DESTRUCTIVE


def verb_action(
    verb: OperationRequest.Action, key: str, *, origin: str, primary: bool = False, variant: str = ""
) -> PageAction | None:
    """One of a resource's verbs as a head control. A destructive one opens
    its confirmation, named, which comes back to ``origin``; the rest post at
    once."""

    back = {"next": origin} if is_destructive(verb) else {}
    return PageAction.of(Press(ACTION_CAPABILITY[verb], key, back, variant=variant), primary=primary)


class OperationView(AskMixin, _ResourcePress, TemplateView):
    """Ask the controller for one action on one resource, answered as every
    ask is, back where the verb was pressed (`next`).

    The action comes from the URL rather than from the class, so adding a verb
    is a route and a phrase rather than another view that does what this one
    already does.
    """

    action = OperationRequest.Action.RECONCILE
    # Which of them a verb answers is its route's (``__init__``).
    http_method_names: Sequence[str] = ("get", "post", "options")

    @property
    def capability(self) -> str:
        return ACTION_CAPABILITY[self.action]

    # Every control for the verb reaches this route, not only its ask's.
    @property
    def runs(self) -> Runs:
        return (self.capability,)

    def back(self) -> str:
        return page_url(Kind.RESOURCE, self.kwargs["key"])

    def payload(self) -> dict[str, Any]:
        asked: dict[str, Any] = {"reason": self.request.POST.get("reason", "").strip()}
        # The routes its page showed, which its address names (``tailnet_device_findings.approval_of``).
        if self.action == OperationRequest.Action.APPROVE_ROUTES:
            asked["routes"] = self.request.GET.getlist("routes")
        return asked

    def target(self) -> str:
        return self.resource.key

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        # A destructive verb's confirmation is a page of its own; any other verb only posts.
        self.http_method_names = ("get", "post", "options") if is_destructive(self.action) else ("post", "options")

    @override
    def get_page_title(self):
        return f"{capability_words(self.capability)} {self.named}?"

    @override
    def body(self):
        """A destructive verb's confirmation, naming what stops."""

        press = PageAction.of(Press(self.capability, self.resource.key, self.request.GET.dict(), confirms=True))
        back = safe_next(self.request, fallback=self.resource.get_absolute_url())
        return (Confirm(tuple(_stopped(self.resource)), press, back),)


def _stopped(resource: ManagedResource) -> Iterator[Body]:
    """What stops with ``resource``: each name it serves, the unit that runs
    it, then what HQ and its people lose (``container_stop.stopping``)."""

    held = served_by().get((resource.spec.get("host", ""), resource.spec.get("name", "")), Serving())
    yield tuple(
        Fact(does, Listed(*(entity_link("service", each) for each in names)))
        for does, names in (
            ("Serves", held.names),
            *((RELATIONS[through].inverse, names) for through, names in held.through),
        )
        if names
    )
    if by := supervision(resource):
        rest = "stops too, with everything else it runs."
        yield Cell(
            "The systemd unit",
            parts=Listed(Cell(by.unit, readout=True, data={"run-by-unit": by.unit}), Cell(rest), join="spaced"),
        )
    yield from check_first(stopping(None, resource).warnings)


class CertificateDownloadView(View):
    def get(self, _request, key):
        resource = get_object_or_404(ManagedResource, key=key)
        held = served(resource)
        certificate_pem = held.certificate_pem if held else ""
        if not certificate_pem:
            return refusal_response(Refused("No verified certificate to download.", code=Code.NOT_FOUND))
        if "PRIVATE KEY-----" in certificate_pem:
            # HQ stored something it should never have: its fault, never the asker's.
            return refusal_response(Refused("The certificate file contains a private key.", code=Code.OPERATION_FAILED))
        return attachment(certificate_pem, f"{resource.key}-public.pem")


class ResourceReportDownloadView(View):
    def get(self, _request, key):
        resource = get_object_or_404(ManagedResource, key=key)
        payload = {
            "schema_version": 1,
            "resource": serialize_resource(resource),
            "operations": [
                {
                    "id": str(operation.id),
                    "action": operation.action,
                    "state": operation.state,
                    "created_at": iso(operation.created_at),
                    "result": operation.result,
                }
                for operation in resource.operations.all()[:50]
            ],
        }
        return attachment(json.dumps(payload, cls=DjangoJSONEncoder, indent=2), f"{resource.key}-status.json")


class ProviderSchemaView(View):
    def get(self, _request):
        return JsonResponse(describe_providers(), json_dumps_params={"indent": 2})
