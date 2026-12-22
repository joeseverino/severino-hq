import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django.core.serializers.json import DjangoJSONEncoder
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils.text import Truncator
from django.views import View
from django.views.generic import TemplateView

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
from hq.platform.application.inventory import service_hostnames
from hq.platform.application.labels import Listed, field_label
from hq.platform.application.moments import moment
from hq.platform.application.pages import PageAction, RecordListMixin, RecordPageMixin, page_context
from hq.platform.application.payload_words import value_words
from hq.platform.application.record_ways import way_here
from hq.platform.application.references import Kind
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import refusal_response, refuse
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
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Group, Row, quiet
from hq.platform.application.tone import Tone
from hq.platform.application.topology_model import RELATIONS
from hq.platform.application.visit_refresh import page_visit
from hq.platform.application.web_addresses import web_url
from hq.platform.application.work_runs import WorkRun, run_rows
from hq.platform.core.templatetags.action_tags import POST_FORM_ID
from hq.platform.core.writes import CommandPress, attachment
lazy from hq.platform.application.certificates import certificate_expires, served
lazy from hq.platform.application.containers.facts import (
    container_band,
    declared_facts,
    runtime_facts,
    source_facts,
    upgrade_facts,
)
lazy from hq.platform.application.page_relations import for_container
lazy from hq.platform.application.projection import iso

from .cells import codes, run
from .models import ApprovalRequest, ManagedResource, OperationRequest
from .names import LEADS_TO
from .observations.portainer import CONTAINER_KIND
from .provider_adapters.tls import PublishedFact
from .provider_spec import ReadoutRow, expiry_phrase
from .providers import PROVIDERS, describe_providers, read_spec, readout_rows, shown_spec
lazy from .container_views import container_detail

if TYPE_CHECKING:
    from hq.platform.application.answers.managed import ManagedResourceListed
    from hq.platform.application.command_routes import Runs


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
    if not value or (row.observed and row.desired and row.observed != row.desired):
        return False
    return title == value or title.endswith(f"{LEADS_TO}{value}")


def _readout_facts(
    readout: tuple[ReadoutRow, ...], relationships: Any, on: Mapping[str, EntityLink]
) -> tuple[Fact, ...]:
    """The readout as facts: what was read, else what HQ asks, each value that
    names a related entity its link, what HQ asks after a reading that differs,
    and the machine ``on`` names after the row it is for."""

    related = {
        said: item.entity
        for group in relationships.groups
        for item in group.items
        for said in (item.entity.label, item.entity.identity)
        if said
    }
    rows = []
    for label, desired, observed, _covers in readout:
        value = str(observed or desired or "")
        said = replace(Cell.of(related[value]) if value in related else Cell(value), readout=True)
        differs = (
            Cell.toned(f"HQ expects {desired}", Tone.SERIOUS) if observed and desired not in ("", observed) else None
        )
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


class ResourceRemoveView(CommandPress):
    """Ask first, then queue removal of the record itself, with why.

    Not a row delete. What this describes lives at a provider, so dropping the
    declaration alone would leave the rewrite or proxy host in place with
    nothing in HQ pointing at it. HQ forgets its row only once a controller
    reports the provider is clear.
    """

    template_name = "control_plane/resource_confirm_remove.html"
    http_method_names: Sequence[str] = ("get", "post")
    submits = REMOVAL_CAPABILITY
    target_argument = "key"
    success_url_name = "control_plane:detail"

    def get(self, request, key):
        resource = get_object_or_404(ManagedResource, key=key)
        capabilities = resource_capabilities(resource)
        forget = capabilities.removal == "forget"
        removal = PageAction.post(REMOVAL_CAPABILITY, key, confirms=True, variant=capabilities.removal_variant)
        named = record_name(resource.kind, resource.spec, resource.key)
        return render(
            request,
            self.template_name,
            {
                "resource": resource,
                "named": named,
                "label": kind_label(resource.kind),
                "removal_allowed": capabilities.removal != "unavailable",
                "removal_explanation": capabilities.removal_reason,
                # Said by the provider, because what breaks depends on which
                # record this is: removing one of four CAA records is
                # housekeeping, and removing the last MX record stops the
                # domain receiving mail.
                "removal_note": _removal_note(resource),
                "spec_rows": _removal_rows(resource),
                "forget": forget,
                "holds_records": bool(PROVIDERS[resource.kind].contains),
                # The reason travels with the press, so it is asked only beside it.
                "removal_reason": _removal_reason() if removal is not None else None,
                "confirm": {
                    "action": removal,
                    "cancel_url": resource.get_absolute_url(),
                },
                **page_context(f"{capabilities.removal_words}: {named}?"),
            },
        )

    def went_to(self, answer):
        # Its confirmation is where it was pressed: it goes to the record, or
        # to the list once the record is forgotten.
        if answer["ok"] and "forgotten" in answer:
            return reverse("control_plane:list")
        return page_url(Kind.RESOURCE, self.kwargs["key"])


class InfrastructureListView(RecordListMixin, TemplateView):
    template_name = "control_plane/resource_list.html"
    resource = INFRASTRUCTURE
    context_object_name = "resources"
    records: list[ManagedResourceListed]
    fields = ("key", "kind", "name", "summary", "standing", "origin_machine", "last_observed_at")
    page_title = "All records"

    @override
    def get_page_actions(self):
        return (
            PageAction.command("infrastructure.resource.create", primary=True),
            PageAction("Services", reverse("control_plane:services")),
            PageAction("Setting reference", reverse("control_plane:providers")),
        )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["changes"] = run_rows(changes(OperationRequest.objects.all(), 12))
        records = context["records"] = record_list(
            self.records,
            query=self.request.GET.get("q", ""),
            kind=self.request.GET.get("type", ""),
        )
        context["table"] = DataTable(
            "Records",
            RECORD_COLUMNS,
            groups=tuple(
                Group(group.label, tuple(Row(_record_cells(row)) for row in group.rows), counted=True)
                for group in records.groups
            ),
            region={"empty": "No records yet.", "filtered": records.filtered, "clear": reverse("control_plane:list")},
        )
        context["changed"] = DataTable(
            "Recent changes",
            CHANGE_COLUMNS,
            tuple(Row(change_cells(run)) for run in context["changes"]),
        )
        return context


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


class InfrastructureDetailView(RecordPageMixin, TemplateView):
    template_name = "control_plane/resource_detail.html"
    resource = INFRASTRUCTURE
    context_object_name = "resource"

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

        return container_detail(self.row, self.request)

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
        crumbs = []
        if self.home and self.home.url:
            crumbs.append((self.home.label, self.home.url))
        return tuple(crumbs)

    @override
    def get_page_actions(self):
        record = self.record
        if record["removal"]["pending"]:
            return ()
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
                PageAction.command(
                    "infrastructure.resource.accept_observed",
                    key,
                    primary=True,
                    query={"next": self.request.get_full_path()},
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
            actions.append(PageAction.command(CERTIFICATE_UPLOAD, key, variant=replaces, primary=True))
        if capabilities.offered.removes:
            actions.append(PageAction.command(REMOVAL_CAPABILITY, key, variant=capabilities.removal_variant))
        return tuple(actions)

    def _certificate_facts(self, way) -> tuple[Fact, ...]:
        """When it expires is its way's row while that is listed; when HQ
        renews it, the day its renewal's window opens, is said while that is to come."""

        name, held = self.record["certificate"]["certificate_name"], served(self.row)
        until = way.waits.until if way.waits else None
        expires = certificate_expires(self.row)
        return (
            Fact("Name", name if name != self.get_page_title() else None),
            Fact("Issuer", held.issuer if held else "Not read yet"),
            Fact("Issued", Cell(moment=moment(held.not_before), form="day") if held and held.not_before else None),
            Fact("Expiry", None if way.listed else expiry_phrase(expires) if expires else "Not read yet"),
            Fact("Renews", Cell(moment=until, form="day") if until else None),
        )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record = self.record
        kind = record["kind"]
        context["page_visit"] = page_visit("resource", record["key"])
        context["status"] = record["standing"]
        # A running container is summarized by what it runs, in its own band.
        if not (self.container and self.container["standing"]):
            context["page_aside"] = "control_plane/_record_status.html"
        # What this resource does, said by its own provider, under its kind
        # unless that is the page's title.
        context["label"] = "" if kind_label(kind) == self.get_page_title() else kind_label(kind)
        # Relationships names the service it is for; the head says it only when
        # that section does not.
        relations = {group.phrase for group in self.relationships.groups}
        context["service_links"] = (
            ()
            if RELATIONS["served_through"].inverse in relations
            else [service["hostname"] for service in record["services"]]
        )
        # A DNS record answers with an address; a proxy sends requests on.
        context["origin_phrase"] = "Points to" if PROVIDERS[kind].answers else "Forwards to"
        # Its ways (the record's own, a running container's update) said once, as their rows.
        container = self.container or {}
        state, sorted_out = container.get("state"), container.get("problems")
        context["way"] = way_here(
            self.request.path,
            web_principal(self.request.user),
            (of_record(kind, record["key"]), state.flow if state is not None else None),
            problems=sorted_out["page"] if sorted_out else None,
            moving=container.get("moving", ()),
        )
        # The page's cut of the queue, which its head's Refresh reads again (action_tags.page_refresh).
        context["problems"] = context["way"].problems
        if self.container is not None:
            context["container"] = self.container
            if item := self.container["item"]:
                context["source_facts"] = source_facts(item, self.container["managed"], self.container["edit"])
                context["runtime_facts"] = runtime_facts(item)
                if plan := self.container["plan"]:
                    context["upgrade_facts"] = upgrade_facts(item.standing, plan)
            else:
                context["declared_facts"] = declared_facts(self.container)
            # Its State names the machine it runs on only where the trail does not.
            machine = self.container.get("machine")
            trailed = machine is not None and self.home is not None and self.home.url == machine.url
            if self.container["standing"]:
                context["container_band"] = container_band(self.container, None if trailed else machine)
        # A change a credential asked for that nobody has answered, said on the
        # page an operator opens when a declaration has not moved.
        # Each said as who asked for it, from the audit row that opened it.
        held = awaiting_approval(record["key"])
        asked = asked_by(ApprovalRequest, held)
        context["awaiting_approval"] = tuple(asked.get(str(item.pk), NOBODY).words for item in held)
        # Nothing for a container: its panel is the sweep's answer and a
        # container declares identity and nothing else.
        readout = () if kind == CONTAINER_KIND else readout_rows(self.row)
        title = self.get_page_title()
        shown = tuple(row for row in readout if not _titled(row, title))
        # The readout row that says where it sends traffic names the machine
        # there, in place of a line of its own saying the same.
        origin = record.get("origin_machine")
        context["origin_row"] = bool(origin) and any(row.label == context["origin_phrase"] for row in shown)
        on = {context["origin_phrase"]: entity_link("machine", origin["name"])} if origin else {}
        context["readout"] = _readout_facts(shown, self.relationships, on)
        # The readings joined to it are raw data beside its own, in one fold.
        # Where a certificate is installed is its own panel, with the names checked there.
        installs = RELATIONS["installs"].phrase
        # The service it belongs to is its trail's, and its title's name.
        own = (self.home.label,) if self.home and self.home.kind == "service" else ()
        context["relationships"] = replace(self.relationships.without(installs, said=own), readouts=())
        context["readouts"] = self.relationships.readouts
        settings = _spec_rows(kind, record["key"], record["spec"], readout)
        context["settings"] = (*settings["primary"], *settings["advanced"])
        waits = context["way"].waits
        context["waits"] = (Fact(waits.title, waits.words or waits.standing.label),) if waits else ()
        if record["certificate"]:
            context["certificate_facts"] = self._certificate_facts(context["way"])
            unused = record.get("unused_names") or ()
            context["not_served"] = (Fact("Not served", codes(unused)),) if unused else ()
        history = operation_history([run for run, _operation in history_runs(self.row)])
        context["history"] = (history,) if history else ()
        context["spec_json"] = _json(record["spec"])
        # The last reading, only where it says something HQ's config does not.
        reading = _json(record["status"])
        context["diagnostic_status"] = "" if reading == context["spec_json"] else reading
        checked = {entity_link("connection", ref).url: names for ref, names in (record.get("checked") or {}).items()}
        places = self.relationships.group(installs)
        context["installed"] = DataTable.of(
            "Installed on",
            INSTALL_COLUMNS,
            [(item.entity, checked.get(item.entity.url, ())) for item in places.items] if places else (),
        )
        served_now = served(self.row)
        facts = served_now.published_facts if served_now else ()
        targets = ManagedResource.objects.filter(key__in=[fact.target for fact in facts])
        saved_to = {target.key: target for target in targets}
        context["saved"] = DataTable.of(
            "1Password", SAVED_COLUMNS, [(fact, saved_to.get(fact.target)) for fact in facts]
        )
        return context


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
        value=lambda place: run(Cell.of(entity_link("service", domain)) for domain in place[1]),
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

    back = {"next": origin} if is_destructive(verb) else None
    return PageAction.command(ACTION_CAPABILITY[verb], key, variant=variant, primary=primary, query=back)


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
        return render(
            request,
            "control_plane/resource_confirm_verb.html",
            {
                "name": name,
                # What else stops with it: HQ's own way of reaching a machine,
                # said before the press, since HQ cannot undo it from here.
                "host": resource.spec.get("host", ""),
                "channels": channels_inside(resource),
                # The unit that runs it, which the verb goes through.
                "supervision": supervision(resource),
                "confirm": {
                    "action": PageAction.post(
                        ACTION_CAPABILITY[self.action], key, confirms=True, query=request.GET.dict()
                    ),
                    "cancel_url": safe_next(request, fallback=resource.get_absolute_url()),
                },
                **page_context(f"{label}?"),
            },
        )


class CertificateDownloadView(View):
    def get(self, _request, key):
        resource = get_object_or_404(ManagedResource, key=key)
        held = served(resource)
        certificate_pem = held.certificate_pem if held else ""
        if not certificate_pem:
            return refusal_response(refuse(Code.NOT_FOUND, "No verified certificate to download."))
        if "PRIVATE KEY-----" in certificate_pem:
            # HQ stored something it should never have: its fault, never the asker's.
            return refusal_response(refuse(Code.OPERATION_FAILED, "The certificate file contains a private key."))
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
