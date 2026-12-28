"""The events HQ was told of, as a readable resource: the one list its page,
the API and MCP's ``list_resource`` read."""

from collections.abc import Mapping
from typing import Annotated, Any, TypedDict, override

from django.db.models import Case, Exists, OuterRef, Q, QuerySet, Value, When
from django.db.models.expressions import Expression
from django.db.models.functions import Concat, Replace, Substr

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.platform.core.models import AuditLog
lazy from hq.domains.control_plane.connection_kinds import connection_kinds
lazy from hq.domains.control_plane.inbound_spec import LOGOUT_ARRIVAL
lazy from hq.domains.control_plane.provider_adapters import INBOUND, OBSERVATIONS
lazy from hq.platform.core.tracing import chain_of

from .answer_fields import DateTime
from .describe import Describe, listed
from .integration_specs import ListFilter, ListRead, ListSort, ListSpan, ResourceSpec, StoredRead
from .labels import field_label, restates
from .page_reads import here
from .projection import iso
from .resources import several_like
from .search_contracts import SearchDefinition, lines, said
from .security import Capability
from .ui import ended
lazy from .entity_links import provider_label
lazy from .history import chain_url

INBOUND_EVENTS = "inbound_events"


# What each filter whose values are read takes, as the model's columns bound them.
_PROVIDERS = several_like("[a-z0-9_-]", 64)
_EVENTS = several_like("[A-Za-z0-9_.:-]", 120)
_SUBJECTS = several_like("[^,]", 255)
# One delivery, asked by its id.
_DELIVERY = r"^[^,]{1,128}$"
# What comes between an event's name and its action (`deployment_review.approved`).
_ACTION_AFTER = "."


class InboundEventItem(TypedDict):
    """One event a provider or HQ's host said happened, and what it made due."""

    id: Annotated[int, Describe("The event's id in HQ.")]
    provider: Annotated[str, Describe("The provider that sent it, by its name in HQ's declarations.")]
    provider_label: Annotated[str, Describe("That provider, as HQ's pages name it.")]
    event: Annotated[
        str, Describe("The provider's name for the event, with its action after a dot where the action matters.")
    ]
    subject: Annotated[str, Describe("What it is about, as the provider names it; empty when it names nothing.")]
    delivery_id: Annotated[str, Describe("The provider's id for the delivery, the same on each retry of it.")]
    source: Annotated[str, Describe(ended(f"Which channel told HQ: {listed(InboundSource.values)}"))]
    outcome: Annotated[
        str,
        Describe(
            ended(
                f"`{InboundOutcome.APPLIED}` where it made readings due, "
                f"`{InboundOutcome.IGNORED}` for an event HQ does not take"
            )
        ),
    ]
    reads: Annotated[list[str], Describe("The reading kinds it made due; empty for an ignored event.")]
    received_at: Annotated[str, DateTime(), Describe("When the provider's request arrived, an ISO 8601 date-time.")]
    applied_at: Annotated[str, DateTime(), Describe("When HQ stored it, an ISO 8601 date-time.")]
    audit: Annotated[
        str,
        Describe(
            "The audit log narrowed to the chain it arrived in, which the reads it asked join; empty while no row is in it."
        ),
    ]


def subject_words(provider: str, subject: str) -> str:
    """An event's subject in the words its provider's declaration reads it in."""

    spec = INBOUND.get(provider)
    return spec.worded(subject) if spec is not None else subject


def event_words(provider: str, event: str) -> str:
    """An event in its provider's declared words, in the tone of what it reports."""

    spec = INBOUND.get(provider)
    return spec.said(event) if spec is not None else field_label(event)


def event_title(provider: str, event: str, subject: str) -> str:
    """An event as a person says it: what happened, and to what."""

    about = subject_words(provider, subject)
    return f"{event_words(provider, event)}{f' on {about}' if about else ''}"


def _worded_event() -> Expression:
    """``event_words`` as SQL reads it, where they are not the words of the event's own name."""

    # The longest first: an action HQ words itself before its event with any other.
    named = {
        name: str(spec.said(name))
        for spec in INBOUND.values()
        for name in sorted((*spec.events, *((LOGOUT_ARRIVAL,) if spec.logout_path else ())), reverse=True)
    }
    worded = (When(_named([name]), then=Value(words)) for name, words in named.items() if not restates(words, name))
    return Case(*worded, default=said("event"))


class EventSearchDefinition(SearchDefinition):
    """An event found by its words, and by its provider's name for it, and
    named as its page names it, under who sent it."""

    @override
    def title(self, instance: Any) -> str:
        return event_title(instance.provider, instance.event, instance.subject)

    @override
    def badge(self, instance: Any) -> str:
        return provider_label(instance.provider)

    @override
    def words(self) -> Mapping[str, Expression]:
        provider = said("provider", {name: provider_label(name) for name in sorted(INBOUND)})
        subject = said("subject")
        # What systemd escapes in a unit's name, as a person reads it (``SystemdName.said``).
        for mark in "-@ ":
            subject = Replace(subject, Value(f"\\x{ord(mark):02x}"), Value(mark))
        return {
            "title": Concat(_worded_event(), Value(" on "), subject),
            "identifiers": lines(provider, said("event"), said("delivery_id")),
            "body": lines(),
        }


def events() -> QuerySet[InboundEvent]:
    """Every event, each with whether the audit log holds a row of the chain
    it arrived in: HQ's own asks leave none, so one that changed nothing has none."""

    chain = Substr(OuterRef("traceparent"), len("00-") + 1, 32)
    return InboundEvent.objects.annotate(audited=Exists(AuditLog.objects.filter(trace=chain)))


def item_of(event: InboundEvent) -> InboundEventItem:
    """``event``, one of ``events``, as the list and a read of one answer it."""

    return {
        "id": event.pk,
        "provider": event.provider,
        "provider_label": provider_label(event.provider),
        "event": event.event,
        "subject": event.subject,
        "delivery_id": event.delivery_id,
        "source": event.source,
        "outcome": event.outcome,
        "reads": list(event.reads),
        "received_at": iso(event.received_at),
        "applied_at": iso(event.applied_at),
        # The annotation ``events`` adds; the model has no such field.
        "audit": chain_url(chain_of(event.traceparent)) if vars(event)["audited"] else "",
    }


def _providers() -> list[tuple[str, str]]:
    """Each provider the install has that tells HQ of events, by the name its pages give it."""

    told = (name for name in INBOUND if name not in connection_kinds() or here((name,)))
    return sorted(((name, provider_label(name)) for name in told), key=lambda each: each[1])


def _event_names() -> list[tuple[str, str]]:
    """Each event those providers are declared to tell of, less one whose readings nothing here takes."""

    told = [INBOUND[provider] for provider, _label in _providers()]
    named = {
        name: str(spec.said(name))
        for spec in told
        for name, due in (*spec.events.items(), *(((LOGOUT_ARRIVAL, ()),) if spec.logout_path else ()))
        if here(kind for kind in due if kind in OBSERVATIONS)
    }
    return sorted(named.items(), key=lambda each: each[1])


def _named(names: list[str]) -> Q:
    """The events of these names, each with any action after its name."""

    named = Q()
    for name in names:
        named |= Q(event=name) | Q(event__startswith=name + _ACTION_AFTER)
    return named


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            INBOUND_EVENTS,
            "Events",
            "What providers and HQ's host told HQ happened, each delivery once, and the readings each made due, "
            "newest first: narrowed by provider, event, subject and when HQ received it.",
            Capability.READ,
            listing=ListRead(
                StoredRead(events(), item_of, "id", example=1),
                sorts=ListSort.both("-applied_at", "Newest event", "Oldest event"),
                filters=(
                    ListFilter(
                        "provider",
                        "Provider",
                        _providers,
                        pattern=_PROVIDERS,
                        description="Only the events these providers sent, by their names in HQ's declarations "
                        "(`github`), comma-separated; absent, every provider's.",
                    ),
                    ListFilter(
                        "event",
                        "Event",
                        _event_names,
                        pattern=_EVENTS,
                        narrows=_named,
                        description="Only the events of these names, comma-separated, each with any action after "
                        "it: `deployment_review` keeps `deployment_review.approved`; absent, every event.",
                    ),
                    ListFilter(
                        "subject",
                        "Subject",
                        typed=True,
                        pattern=_SUBJECTS,
                        description="Only the events about these subjects, each as its provider names it "
                        "(`example/site`, a repository's full name), comma-separated; absent, every subject.",
                    ),
                    ListFilter("source", "Source", InboundSource.choices),
                    ListFilter("outcome", "Outcome", InboundOutcome.choices),
                    # An event found by the delivery id in its provider's log.
                    ListFilter(
                        "delivery",
                        "Delivery",
                        typed=True,
                        lookup="delivery_id",
                        pattern=_DELIVERY,
                        description="Only the event of this delivery, by the provider's delivery id; "
                        "absent, every delivery.",
                    ),
                ),
                span=ListSpan("applied_at", "Received"),
            ),
            web_route="control_plane:events",
            # A delivery id pasted from the provider's log finds its event.
            search=EventSearchDefinition.of(
                InboundEvent,
                "pk",
                (),
                timestamp_field="applied_at",
            ),
        ),
    )
