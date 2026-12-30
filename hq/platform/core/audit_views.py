"""The audit log and one entry in it."""

from collections.abc import Mapping
from datetime import timedelta
from functools import cached_property
from typing import Any, override

from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import DetailView, TemplateView

from hq.platform.application import approval_review, approvals, history
from hq.platform.application.audit_specs import audit_rows
from hq.platform.application.display_words import Code
from hq.platform.application.doors import NOBODY, Attribution, door_words
from hq.platform.application.entity_links import entity_link, record_label
from hq.platform.application.integration_specs import BEFORE_FIELD, SINCE_FIELD
from hq.platform.application.labels import Listed, dotted
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import Span
from hq.platform.application.page_body import History, Notice, Part, Section, changed
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.payload_words import path_words, value_words
from hq.platform.application.projection import projection_scope
from hq.platform.application.quoted import Quoted
from hq.platform.application.references import Kind, pages_of, resolve
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, Principal, web_principal
from hq.platform.application.tables import Cell, Fact, Field
from hq.platform.application.url_query import with_query
lazy from hq.domains.control_plane.playbook_models import SourceProposal
lazy from hq.platform.application.app_update_approval import carried_said, reach_fact
lazy from hq.platform.application.automation_adoption import operation_registry
lazy from hq.platform.application.automation_sources import (
    Reviewed,
    adopted_revision,
    decisions,
    of_audit_entry,
    playbook_table,
    scan_notices,
)
lazy from hq.platform.application.held_answer import awaiting_ids, request_url

from .audit_words import (
    called,
    changed_in,
    masked,
    message_of,
    operation_title,
    subject_key,
    subject_reference,
    who,
)
from .facets import Timing
from .models import AuditLog

# ``?about=<key>``: the log narrowed to every row about one record.
ABOUT = "about"


class AuditLogListView(ListPageMixin, TemplateView):
    """The ``audit`` list read as one history: each operation one line, what
    it changed folded beneath it, and the deploys and container starts HQ's
    readings hold between them."""

    # A security log: read apart from the baseline READ a viewer holds.
    required_capability = Capability.READ_AUDIT_LOG
    resource = "audit"
    page_size = 50
    page_title = "Audit log"
    table_empty_remedy = False
    table_selectable = True
    # The columns every table of history draws, each sorted here by its field.
    table_columns = tuple(
        Field(label, sort=sort, css=css)
        for (label, css), sort in zip(
            history.COLUMNS, ("object_type", "created_at", "user__username", "action", "message"), strict=True
        )
    )
    table_search_placeholder = "Search the log…"
    draws_records = True

    @override
    def get_page_actions(self):
        listing = reverse("core:audit_list")
        awaiting = self._awaiting()
        waiting = len(awaiting_ids(web_principal(self.request.user)))
        # The way to what waits is offered while something does, and on its
        # own view so there is a way back.
        actions: list[PageAction] = []
        if self._about():
            actions.append(PageAction("All entries", listing))
        elif waiting or awaiting:
            actions.append(PageAction("All entries", listing, primary=not awaiting))
            actions.append(
                PageAction(
                    str(dotted("Held requests", waiting)),
                    f"{listing}?awaiting=1",
                    primary=awaiting,
                )
            )
        # How the work behind these changes went is recorded there.
        actions.append(PageAction("Runs", reverse("jobs:list")))
        return tuple(actions)

    @override
    def get_page_lede(self) -> str:
        about = self._about_name
        return f"Entries about {about}." if about else self.page_lede

    @override
    def list_query(self):
        """Read as history, newest first, unsearched, not a queue, of every
        action and of no one chain, a page is a page of events, one line per
        chain; one chain asked is every row of it."""

        asked = super().list_query()
        default = self.listing.sorts[0].name
        history_read = not (
            self._awaiting()
            or asked.get("query")
            or asked.get("sort", default) != default
            or asked.get("action")
            or asked.get(history.CHAIN)
        )
        if asked.get(history.CHAIN):
            # A job's chain may be routine work alone, which it is asked for.
            return {**asked, "routine": True, "reads": True}
        return {**asked, "events": True} if history_read else asked

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return {**context, "awaiting": self._awaiting(), "events": context["object_list"]}

    @cached_property
    def _entries(self) -> tuple:
        page = self.records(AuditLog.objects.select_related("user"))
        # As the list read took it, each moment of its span a moment.
        asked = self.spec.query.model_validate(self.list_query()).model_dump()
        if not asked.get("events"):
            return tuple(history.entries(page))
        # What each operation changed is read from the rows its filters keep.
        rows = audit_rows(web_principal(self.request.user), about=self._about())
        within = rows.filter(self.listing.keeps(asked, searched=False))
        with projection_scope():
            moments = history.external(self._external_sources(asked), **self._span(page, within, asked))
        return tuple(history.entries(page, moments, within=within))

    @override
    def rows(self, items):
        """Each event, then what it changed, folded beneath it in the same columns."""

        return [line for event in self._entries for line in event.lines]

    @override
    def drawn(self, label, table, rows):
        return history.table(
            label,
            (history.HistoryGroup(self._entries),),
            table["columns"],
            selectable=table["selectable"],
            sorted_by=table["selected_sort"],
        )

    @override
    def table(self):
        if self._about():
            empty = f"Nothing has been recorded about {self._about_name}."
        else:
            empty = "Nothing needs your approval." if self._awaiting() else "Nothing has been recorded yet."
        return {**super().table(), "empty": empty}

    def _external_sources(self, asked) -> frozenset[str]:
        chosen = set((asked.get("source") or "").split(",")) - {""}
        return history.EXTERNAL.intersection(chosen) if chosen else history.EXTERNAL

    def _span(self, page, within, asked) -> dict:
        """The stretch of time this page covers, so each moment lands on one page.

        From the page's oldest event (unbounded on the last page) up to the
        oldest event of the page before (unbounded on the first).
        """

        read, span = self.collection, {}
        if read["next"] and page:
            span["since"] = page[-1].created_at
        if read["previous"]:
            start = read["previous"] * self.page_size
            before = history.heads(within).order_by(*self.listing.sorts[0].ordering)[start - 1 : start]
            span["until"] = next(iter(before.values_list("created_at", flat=True)), None)
        # Within the page's stretch and the span asked both.
        if since := asked.get(SINCE_FIELD):
            span["since"] = max(filter(None, (span.get("since"), since)))
        if before := asked.get(BEFORE_FIELD):
            span["until"] = min(filter(None, (span.get("until"), before)))
        return span

    def _about(self) -> str:
        """``?about=<key>``: the record whose whole story the log is narrowed to."""

        return self.request.GET.get(ABOUT, "").strip()

    @cached_property
    def _about_name(self) -> str:
        """The record the log is narrowed to, by the name it stands for; "" for none."""

        about = self._about()
        return subject_words(about, web_principal(self.request.user)) if about else ""

    def _awaiting(self) -> bool:
        """The log narrowed to requests still waiting for a person."""

        return self.request.GET.get("awaiting") == "1"


# The kind of thing each metadata value names, by its key: its words and page
# are ``entity_link``'s, never its stored code. No declaration of the metadata
# keys exists to hold this: each writer names its own keys.
_NAMES: Mapping[str, Kind] = {
    "capability": Kind.CAPABILITY,
    "controller_id": Kind.CONTROLLER,
    "device": Kind.DEVICE,
    "provider": Kind.PROVIDER,
    "reason": Kind.REFUSAL,
}


def metadata_rows(metadata: Mapping[str, Any], said: Attribution) -> tuple[Fact, ...]:
    """Each metadata fact the rows above leave unsaid: its value in words,
    linked to the page of the thing it names where it names one. An agent
    the Who row reads by its name is still said here as the client id it was
    verified as."""

    stated = _STATED_ABOVE if said.words_as_stored(str(metadata.get("actor") or "")) else _STATED_ABOVE - {"actor"}
    rows = []
    for key, value in sorted(metadata.items()):
        if key in stated:
            continue
        if key == Timing.key:
            took = timedelta(milliseconds=value.get("duration_ms") or 0)
            rows.append(Fact("Duration", Span(took) if took else None))
            continue
        kind = _NAMES.get(key)
        link = entity_link(kind, value) if kind is not None and isinstance(value, str) and value else None
        rows.append(Fact(path_words((key,)), link or Quoted(value_words(value))))
    return tuple(rows)


# The metadata an event's page says in rows of their own rather than under
# "Metadata": who acted, through which door and who approved it are the Who row's.
# What started it is the chain's, and the record it is about the About row's.
_STATED_ABOVE = frozenset(
    {"changes", "operation", "actor", "interface", "approved_by", "approval", "cause", "trace", "subject"}
)


def operation_words(event: AuditLog) -> str:
    """How an event's page names the operation ``event`` was written in: in the
    words that declared it, else as a request through its door, never by its route."""

    if not (event.metadata or {}).get("operation"):
        return ""
    return operation_title(event) or f"A request {door_words(event.interface)}"


def subject_words(subject: str, principal: Any) -> str:
    """What the thing an event is about (``subject_reference``) is called: a
    declaration by its record's name, anything else by the thing it names."""

    about = subject_reference(subject)
    if about.kind == Kind.RESOURCE:
        return record_label(about.identity)
    found = resolve(subject, principal=principal)
    return found.label if found is not None else subject


def about_url(key: str) -> str:
    """The log narrowed to one record's whole story (``?about=``)."""

    return with_query(reverse("core:audit_list"), {ABOUT: key})


class AuditLogDetailView(PageMixin, DetailView):
    """One event, in full, and what sits either side of it.

    The list can only ever show a line per event. What an audit trail is
    actually consulted for is the question behind the line (which field
    moved, what the value was before, what else the same action touched) and
    none of that fits in a row. So every row leads here.
    """

    required_capability = Capability.READ_AUDIT_LOG
    model = AuditLog
    context_object_name = "event"

    @override
    def get_queryset(self):
        return AuditLog.objects.select_related("user")

    @cached_property
    def scan(self):
        """The scan result this event records being read, reviewed, if it records one."""

        return of_audit_entry(self.object)

    @override
    def get(self, request, *args, **kwargs):
        # An entry about a held request is read on the request's own page.
        self.object = self.get_object()
        if (held := approvals.for_audit_event(self.object)) is not None:
            return redirect(request_url(held.pk))
        return super().get(request, *args, **kwargs)

    @override
    def get_page_title(self):
        # What happened, and to what kind of thing.
        event = self.object
        return str(dotted(event.get_action_display(), event.object_type and event.type_label))

    @override
    def get_page_actions(self):
        # A scan's read, while it waits: Adopt all and Reject all.
        return decisions(self.scan, web_principal(self.request.user), diff=False)

    page_trail = (("Audit log", reverse_lazy("core:audit_list")),)

    @override
    def body(self):
        """The entry, what it changed, the scan it records being read as it is
        decided on, then the entries beside it."""

        event, scan, reader = self.object, self.scan, web_principal(self.request.user)
        metadata = event.metadata or {}
        attributed = who(event)
        changes = approval_review.ChangePreview(label="Changes", rows=changed_in(event), lines=(), made=True)
        return (
            Section("Event", (*self._facts(attributed), *(_scan_facts(scan) if scan else ()))),
            # Everything else in the metadata, minus what those rows already say.
            None if masked(event) else Section("Metadata", metadata_rows(metadata, attributed)),
            changed(changes),
            *(self._scanned(scan, reader) if scan else ()),
            Section("Other entries", History(groups=self._other_entries(event))),
        )

    def _facts(self, attributed: Attribution) -> tuple[Fact, ...]:
        event = self.object
        subject = subject_key(event)
        # The page its record is read on, which for a part of one is the whole's.
        page = next(iter(pages_of((subject_reference(subject),)).values()), "") if subject else ""
        # A row about the operation itself has its id as its object's, already said there.
        operation_id = Code(event.operation_id) if event.operation_id != event.object_id else None
        return (
            Fact("When", event.created_at),
            Fact("Who", attributed.asker, Linked(attributed.approved, attributed.approval_url)),
            Fact(
                "Object",
                event.object_type
                and Listed(
                    Linked(called(event), page)
                    if page and called(event)
                    else Quoted(called(event) or event.type_label),
                    Cell(f"#{event.object_id}" if event.object_id else "", muted=True),
                    join="spaced",
                ),
            ),
            Fact(
                "About",
                subject and Linked(subject_words(subject, web_principal(self.request.user)), about_url(subject)),
            ),
            Fact("Operation", Listed(operation_words(event), operation_id, join="spaced")),
            Fact("Message", Quoted(message_of(event))),
        )

    def _scanned(self, scan: Reviewed, reader: Principal) -> tuple[Part | None, ...]:
        """Each playbook the scan changes, with Adopt and Reject while it
        waits, under what stops HQ adopting it and what adopting it ends."""

        table = playbook_table(operation_registry().values(), scan, reader, every=False)
        return (
            *scan_notices(scan),
            Notice("More access", tuple(scan.unmarked)) if scan.unmarked else None,
            Section("Playbooks", table),
            changed(scan.preview) if scan.preview else None,
        )

    def _other_entries(self, event: AuditLog) -> tuple[history.HistoryGroup, ...]:
        """The entries beside this one, one group each, as lines of the
        history: the rest of the chain it is part of, each of its operations a
        line with what it changed beneath it, then everything else to its
        object, which folds away under the first."""

        others = AuditLog.objects.exclude(pk=event.pk).select_related("user")
        groups = []
        if event.trace and (steps := history.chain(event.trace, others)):
            groups.append(history.HistoryGroup(steps, history.ENTRIES))
            others = others.exclude(trace=event.trace)
        if event.object_type and event.object_id:
            to_object = list(others.filter(object_type=event.object_type, object_id=event.object_id)[:20])
            if to_object:
                groups.append(
                    history.HistoryGroup(
                        tuple(history.entries(to_object)),
                        "Everything else to this object",
                        "audit-object-history" if groups else "",
                    )
                )
        return tuple(groups)


def _scan_facts(scan: Reviewed) -> tuple[Fact, ...]:
    """The commit a scan read, the one adopted, and who rejected it."""

    proposal = scan.plan.proposal
    (rejected,) = history.who_did_each(
        history.asking(SourceProposal, (proposal,), changed="rejected_at"),
    )
    by = f" by {proposal.author}" if proposal.author else ""
    return (
        Fact("Commit read", Quoted(f"{scan.revision} on {proposal.branch}{by}")),
        Fact("Commit adopted", Code(adopted_revision())),
        *(reach_fact(*said) for said in (carried_said(scan.commits()) if scan.pending else ())),
        Fact("Rejected by", rejected.get(str(proposal.pk), NOBODY).words),
        Fact("Rejected", proposal.rejected_at),
    )
