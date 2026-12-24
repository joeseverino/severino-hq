import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.text import Truncator, get_text_list
from django.views import View
from django.views.generic import TemplateView

from hq.platform.application.action_links import Press
from hq.platform.application.asks import AskMixin
from hq.platform.application.capabilities import capability_words, command_spec
from hq.platform.application.certificates import UPLOAD as CERTIFICATE_UPLOAD
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.conditions import DRIFTED, holding
from hq.platform.application.contracts import Effect
from hq.platform.application.display_words import Code as Verbatim
from hq.platform.application.doors import NOBODY
from hq.platform.application.entity_links import EntityLink, entity_link, kind_label, page_url, record_name
from hq.platform.application.freshness import reading_age
from hq.platform.application.history import asked_by
from hq.platform.application.infrastructure import RecordState, serialize_resource
from hq.platform.application.instances import of_record, record_way, taken_by
from hq.platform.application.inventory import changed_outside, service_hostnames
from hq.platform.application.labels import Listed, field_label, say
from hq.platform.application.moments import moment
from hq.platform.application.page_body import Confirm, Filters, Notice, Problems, Readout, Section, Select, listed
from hq.platform.application.pages import PAGE, PageAction, page_context
from hq.platform.application.payload_words import value_words
from hq.platform.application.pieces import Partial
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_errors import Refused
from hq.platform.application.record_pages import RecordListMixin, RecordPageMixin
from hq.platform.application.record_ways import WayHere, way_here
from hq.platform.application.references import Kind
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import refusal_response
from hq.platform.application.relationships import relationships_for
from hq.platform.application.resource_capabilities import (
    REMOVAL_CAPABILITY,
    channels_inside,
    resource_capabilities,
)
from hq.platform.application.resource_context import (
    awaiting_approval,
    capabilities_of,
    record_list,
    stored,
)
from hq.platform.application.resource_operations import (
    ACTION_CAPABILITY,
    READS_AGAIN,
    changes,
    history_runs,
    supervision,
)
from hq.platform.application.resource_refusals import INFRASTRUCTURE
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next, web_principal
from hq.platform.application.service_context import operation_history
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Group, Piece, Row, codes, links, quiet
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.topology_model import RELATIONS
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.application.work_runs import WorkRun, run_rows
from hq.platform.core.templatetags.action_tags import POST_FORM_ID
from hq.platform.core.writes import CommandPress, attachment
lazy from hq.platform.application.certificates import certificate_expires, served
lazy from hq.platform.application.command_targets import page_named
lazy from hq.platform.application.containers.facts import declared_facts
lazy from hq.platform.application.page_relations import for_container, relations
lazy from hq.platform.application.projection import iso
lazy from hq.platform.application.references import referenced_by
lazy from hq.platform.application.related import related

from .models import ApprovalRequest, ManagedResource, OperationRequest
from .names import LEADS_TO
from .observations.portainer import CONTAINER_KIND
from .provider_adapters.tls import PublishedFact
from .provider_spec import ReadoutRow, expiry_phrase
from .providers import PROVIDERS, describe_providers, read_spec, readout_rows, shown_spec
lazy from .container_views import WatchedContainer

if TYPE_CHECKING:
    from hq.platform.application.answers.managed import ManagedResourceListed
    from hq.platform.application.command_routes import Runs
    from hq.platform.application.page_body import Body
    from hq.platform.application.pages import Crumb
    from hq.platform.application.topology_model import RelationGroup


def _removal_reason():
    """Why a record is removed, as its removal takes it. The confirmation
    button posts through the page's shared form (``POST_FORM_ID``), so the
    field joins that form by its ``form`` attribute."""

    form = command_form_class(command_spec(REMOVAL_CAPABILITY), fields=("reason",))()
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


def _removal_note(resource) -> str:
    """What this particular removal costs, if the provider says."""

    note = PROVIDERS[resource.kind].removal_note
    if note is None:
        return ""
    # A confirmation page that cannot render is worse than one missing a
    # sentence, and this is the page an operator uses to stop.
    return read_spec(resource.kind, resource.spec, note) or ""


def _above(resource: ManagedResource, name: str) -> tuple[Crumb, ...]:
    """What the page that confirms a press on ``resource`` hangs from: the record it was pressed on."""

    return (page_named("control_plane:list"), (name, resource.get_absolute_url()))


class ResourceRemoveView(CommandPress):
    """Ask first, then queue removal of the record itself, with why.

    Not a row delete. What this describes lives at a provider, so dropping the
    declaration alone would leave the rewrite or proxy host in place with
    nothing in HQ pointing at it. HQ forgets its row only once a controller
    reports the provider is clear.
    """

    http_method_names: Sequence[str] = ("get", "post")
    submits = REMOVAL_CAPABILITY
    target_argument = "key"
    success_url_name = "control_plane:detail"

    def get(self, request, key):
        resource = get_object_or_404(ManagedResource, key=key)
        capabilities = resource_capabilities(resource)
        forget = capabilities.removal == "forget"
        removal = PageAction.of(Press(REMOVAL_CAPABILITY, key, confirms=True, variant=capabilities.removal_variant))
        named = record_name(resource.kind, resource.spec, resource.key)
        rows = _removal_rows(resource)
        # Said by the provider, because what breaks depends on which record
        # this is: removing one of four CAA records is housekeeping, and
        # removing the last MX record stops the domain receiving mail.
        costs = _removal_note(resource)
        refused = capabilities.removal == "unavailable"
        does = (
            f"HQ stops tracking {named}{' and the records in it' if PROVIDERS[resource.kind].contains else ''}. "
            "Nothing live is deleted. HQ leaves it alone until you manage it again."
            if forget
            else "HQ deletes the live record, then its own record once the deletion is confirmed."
        )
        said = (
            Notice("", capabilities.removal_reason, tone="error") if refused else Cell(does),
            *((Notice("", costs),) if costs else ()),
            rows["primary"],
            # At equal weight, defaults nobody chose crowd the rows that say what is about to go.
            Section("Other settings", rows["advanced"], folded=True),
        )
        press = None if refused else removal
        # The reason travels with the press, so it is asked only beside it.
        confirm = Confirm(said, press, resource.get_absolute_url(), asks=_removal_reason() if press else None)
        title = f"{capabilities.removal_words}: {named}?"
        return render(request, PAGE, {**page_context(title, trail=_above(resource, named)), "sections": (confirm,)})

    def went_to(self, answer):
        # Its confirmation is where it was pressed: it goes to the record, or
        # to the list once the record is forgotten.
        return reverse("control_plane:list") if "forgotten" in answer else self.refused_to()

    def refused_to(self):
        return page_url(Kind.RESOURCE, self.kwargs["key"])


class InfrastructureListView(RecordListMixin, TemplateView):
    resource = INFRASTRUCTURE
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
        every = reverse("control_plane:list")
        return (
            Filters(
                clear=every,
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
                region={"empty": "No records yet.", "filtered": found.filtered, "clear": every},
            ),
            Section(
                "Recent changes",
                listed(
                    CHANGE_COLUMNS,
                    (Row(change_cells(run)) for run in run_rows(changes(OperationRequest.objects.all(), 12))),
                ),
            ),
        )


RECORD_COLUMNS = (
    Field("Name", kind="identifier"),
    Field("State", kind="status", css="key-col"),
    Field("Reading", kind="status", css="date-col", drop=1),
)
CHANGE_COLUMNS = (
    Field("Record", kind="identifier"),
    Field("Change", drop=3),
    Field("Result", css="key-col"),
    Field("By", drop=2),
    Field("Time", kind="status", css="date-col", drop=1),
)
# The characters of a change's note its row shows; its run's page says it whole.
_NOTE_SHOWN = 120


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
            Cell.state(RecordState(standing["state"]), title=standing.get("detail", "")),
            lines=(Cell(moment=since, muted=True),) if since else (),
        ),
        Cell(piece=reading_age(at=moment(row["last_observed_at"])), muted=True),
    )


def change_cells(asked: WorkRun) -> tuple[Cell, ...]:
    """A change's row: its record, what was asked, how it ended or stands, who asked and when."""

    note = Truncator(asked.note).chars(_NOTE_SHOWN)
    return (
        # A record a change ended (a pull request its merge closed) is gone, the change kept.
        Cell.of(asked.record) if asked.record else Cell("Record ended", muted=True),
        Cell(asked.title),
        replace(Cell.state(asked.word), parts=Listed(Cell(note) if note else None, join="spaced")),
        Cell(asked.by.words),
        Cell(moment=asked.created_at, muted=True),
    )


def _waits(way: WayHere) -> tuple[Fact, ...]:
    """The step a record's way waits at, as a fact of the record."""

    return (Fact(way.waits.title, way.waits.words or way.waits.standing.label),) if way.waits else ()


class InfrastructureDetailView(RecordPageMixin, TemplateView):
    resource = INFRASTRUCTURE
    visits = "resource"

    @cached_property
    def row(self) -> ManagedResource:
        """The record as stored, which what may be done to it is asked of."""

        return stored(self.record["key"])

    @cached_property
    def capabilities(self):
        return capabilities_of(self.row)

    @cached_property
    def container(self):
        """What the sweep knows about a watched container, and nothing otherwise."""

        if self.record["kind"] != CONTAINER_KIND:
            return None

        return WatchedContainer(self.row, self.request)

    @override
    def get_page_title(self):
        return self.record["name"]

    @override
    def get_page_lede(self):
        # Its kind is the heading of its first section, or its own page's parts
        # say it, so only a record named for its type says what it does here.
        kind = self.record["kind"]
        return PROVIDERS[kind].summary if kind_label(kind) == self.get_page_title() else ""

    @cached_property
    def all_relationships(self):
        """Every relation, for what the page derives from them (its home)."""

        return relationships_for(Kind.RESOURCE.of(self.record["key"]), principal=web_principal(self.request.user))

    @cached_property
    def relationships(self):
        """The relations the section shows: less what the page says elsewhere."""

        found = self.all_relationships
        if self.record["kind"] == CONTAINER_KIND:
            return for_container(found)
        return found

    @cached_property
    def home(self):
        """The machine, service or domain this declaration belongs to, if any."""

        return self.all_relationships.of or next(
            (
                item.entity
                for group in self.all_relationships.groups
                for item in group.items
                if item.entity.kind in ("machine", "service", "zone")
            ),
            None,
        )

    @override
    def get_page_trail(self):
        return ((self.home.label, self.home.url),) if self.home and self.home.url else ()

    @override
    def get_page_actions(self):
        record = self.record
        key = record["key"]
        capabilities = self.capabilities
        drifted = bool(holding(record["conditions"], DRIFTED))
        provider = PROVIDERS[record["kind"]]
        # A press a step of the record's way takes is that way's, drawn in its card alone.
        way = record_way(record["kind"])
        actions = [
            verb_action(
                verb,
                key,
                origin=self.request.get_full_path(),
                primary=verb == "renew",
                # Applying a record that only reports on itself reads it again.
                variant=READS_AGAIN if verb == "reconcile" and provider.reported_fields else "",
            )
            for verb in capabilities.page_verbs
            if way is None or taken_by(ACTION_CAPABILITY[verb]) is not way
        ]
        if drifted:
            # Changed outside HQ. Keeping that loses nothing, so it leads, and
            # restoring HQ's copy is the button beside it rather than the only one.
            actions.insert(
                0,
                PageAction.of(
                    Press("infrastructure.resource.accept_observed", key, {"next": self.request.get_full_path()}),
                    primary=True,
                ),
            )
        console = (
            web_url(provider.console({**record["spec"], **record["status"]}))
            if provider.console and provider.console_label
            else ""
        )
        if console:
            actions.insert(0, PageAction(provider.console_label, console, primary=not drifted))
        if edit := capabilities.offered.edit(key, next=self.request.get_full_path()):
            actions.append(edit)
        if provider.material_capability:
            replaces = "replace" if record["status"].get("certificate_available") else ""
            actions.append(PageAction.of(Press(CERTIFICATE_UPLOAD, key, variant=replaces), primary=True))
        if remove := capabilities.offered.remove(key):
            actions.append(remove)
        return (*actions, *self._copies())

    def _copies(self) -> tuple[PageAction, ...]:
        """What was done to it and what it is, to read or to keep, a removal under way or not; its PEM where there is one."""

        key = self.record["key"]
        pem = PageAction("Download PEM", reverse("control_plane:certificate_download", args=[key]), keeps=True)
        return (
            PageAction("Audit log", with_query(reverse("core:audit_list"), {"about": key}), keeps=True),
            PageAction("Download JSON", reverse("control_plane:report_download", args=[key]), keeps=True),
            *((pem,) if self.record["status"].get("certificate_available") else ()),
        )

    def _certificate_facts(self, way) -> tuple[Fact, ...]:
        """When it expires is its way's row while that is listed; when HQ
        renews it, the day its renewal's window opens, is said while that is
        to come, and else the step its way waits at."""

        name, held = self.record["certificate"]["certificate_name"], served(self.row)
        until = way.waits.until if way.waits else None
        expires = certificate_expires(self.row)
        return (
            Fact("Name", Quoted(name) if name != self.get_page_title() else None),
            Fact("Issuer", Quoted(held.issuer) if held else "Not read yet"),
            Fact("Issued", Cell(moment=moment(held.not_before), form="day") if held and held.not_before else None),
            Fact("Expiry", None if way.listed else expiry_phrase(expires) if expires else "Not read yet"),
            *((Fact("Renews", Cell(moment=until, form="day")),) if until else _waits(way) if expires else ()),
            Fact("Names", codes(self.record["certificate"]["domains"])),
        )

    @cached_property
    def way(self) -> WayHere:
        """Its ways (the record's own, a running container's update) said once, as their rows."""

        container, key = self.container, self.record["key"]
        state = container.state if container else None
        return way_here(
            self.request.path,
            web_principal(self.request.user),
            (of_record(self.record["kind"], key), state.flow if state is not None else None),
            problems=container.problems["page"] if container and container.problems else None,
            moving=container.moving if container else (),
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

        return operation_history(self.runs)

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
            Notice("Removal in progress", "HQ deletes this record once the deletion is confirmed.")
            if record["removal"]["pending"]
            else None,
            self._awaiting(),
            Problems(),
            *(self.container.sections(self.home, self.region("upgrade")) if self.container else ()),
            *(self._certificate(found.group(installs)) if record["certificate"] else (self._says(),)),
            self._saved_to(),
            *relations(related_here),
            *related(*referenced_by(record["kind"], record["key"], principal=web_principal(self.request.user))),
            Section(
                "Raw data",
                (
                    Section("HQ's config", Readout(config)),
                    # The last reading, only where it says something HQ's config does not.
                    Section("Last reading", Readout("" if reading == config else reading)),
                    *(Section(label, Readout(said), folded=True) for label, said in found.readouts),
                ),
                folded=True,
            ),
            self.region("history"),
        )

    def _awaiting(self) -> Notice | None:
        """A change a credential asked for that nobody has answered, each said
        as who asked for it, from the audit row that opened it. Said here too,
        since this page is where an operator asks why a declaration has not moved."""

        held = awaiting_approval(self.record["key"], web_principal(self.request.user))
        if not held:
            return None
        asked = asked_by(ApprovalRequest, held)
        names = get_text_list([str(asked.get(str(item.pk), NOBODY).words) for item in held], "and")
        return Notice(
            counted(len(held), "change waiting for your approval", "changes waiting for your approval"),
            say(t"Requested by {Phrase(names)}. Nothing is written or queued yet."),
            (PageAction("Review and decide", with_query(reverse("core:audit_list"), {"awaiting": 1}), primary=True),),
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
        checked there, why it is nowhere, and the places the last check could not read; then what uses it."""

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
        said = Notice("Not installed", error) if error else Cell("" if missed else "Not installed anywhere yet.")
        return (
            # Its heading tells it from the places beside it, so it is no page's title said again.
            Section("Certificate", (self._certificate_facts(self.way),)),
            Section("Installed on", (installed if installed.things else said, Section("Not checked", missed))),
            self._used_by(),
        )

    def _used_by(self) -> Section:
        """A certificate from the side of what it serves, and the names on it nothing is served under."""

        used = tuple(entity_link("service", each) for each in self.record["used_by"])
        unused = self.record.get("unused_names") or ()
        if not used:
            return Section("Used by", Cell("No service uses this certificate."))
        return Section(
            "Used by",
            (
                Cell(parts=Listed(*map(Cell.of, used)), fit=True),
                (Fact("Not served", codes(unused)),) if unused else (),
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


class OperationView(AskMixin, View):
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
        return {"reason": self.request.POST.get("reason", "").strip()}

    def target(self) -> str:
        return get_object_or_404(ManagedResource, key=self.kwargs["key"]).key

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        # A destructive verb's confirmation is a page of its own; any other verb only posts.
        self.http_method_names = ("get", "post", "options") if is_destructive(self.action) else ("post", "options")

    def get(self, request, key):
        """A destructive verb's confirmation, naming what stops."""

        resource = get_object_or_404(ManagedResource, key=key)
        name = record_name(resource.kind, resource.spec, resource.key)
        label = f"{capability_words(ACTION_CAPABILITY[self.action])} {name}"
        press = PageAction.of(Press(ACTION_CAPABILITY[self.action], key, request.GET.dict(), confirms=True))
        confirm = Confirm(
            tuple(_stopped(name, resource)), press, safe_next(request, fallback=resource.get_absolute_url())
        )
        return render(
            request, PAGE, {**page_context(f"{label}?", trail=_above(resource, name)), "sections": (confirm,)}
        )


def _stopped(name: str, resource: ManagedResource) -> Iterator[Body]:
    """What stops with ``resource``: the unit that runs it, and HQ's own way of
    reaching a machine, said before the press, since HQ cannot undo it from here."""

    serves = "stops running, and whatever it serves stops answering until it is started again."
    yield Cell(name, name=True, parts=Listed(Cell(serves), join="spaced"))
    if by := supervision(resource):
        rest = "runs it, so HQ stops the unit and everything else it runs with it."
        yield Cell(
            "The systemd unit",
            parts=Listed(Cell(by.unit, readout=True, data={"run-by-unit": by.unit}), Cell(rest), join="spaced"),
        )
    host = resource.spec.get("host", "")
    for channel in channels_inside(resource):
        ref = channel.connection_ref
        runs = "runs in it, so HQ cannot start it again." if channel.carries_its_verbs else "runs in it."
        cut = f" HQ off from {get_text_list(list(channel.machines), 'and')}" if channel.machines else ""
        yield Notice(
            f"Stopping it cuts{cut}" if cut else "Stopping it stops HQ's connection",
            (
                Cell(
                    "The connection",
                    parts=Listed(
                        Cell(ref, readout=True, data={"cuts-connection": ref}),
                        Cell(runs),
                        join="spaced",
                    ),
                ),
                *(
                    (
                        f"To start it again on {host}, run:",
                        Cell(
                            piece=Piece(Partial.COMMAND, {"text": channel.start.command}, words=channel.start.command)
                        ),
                    )
                    if channel.start
                    else (f"To start it again, start the container on {host} itself.",)
                ),
            ),
        )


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
