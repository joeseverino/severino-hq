"""The events HQ was told of, as a readable resource: the one list its page,
the API and MCP's ``list_resource`` read."""

from typing import Annotated, Any, TypedDict, override

from django.db.models import Q

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
lazy from hq.domains.control_plane.provider_adapters import INBOUND
lazy from hq.platform.core.tracing import chain_of

from .answer_fields import DateTime
from .describe import Describe, listed
from .integration_specs import DetailRead, ListFilter, ListRead, ListSort, ListSpan, ResourceSpec
from .labels import field_label
from .projection import guarded, iso, page_of
from .record_errors import RecordNotFound
from .records.fields import RecordId
from .resources import BoundedQuery, several_like
from .search_contracts import SearchDefinition
from .security import Capability
from .tone import words_and_tone
from .ui import ended
lazy from .entity_links import provider_label
lazy from .history import chain_url

INBOUND_EVENTS = "inbound_events"


class InboundEventQuery(BoundedQuery):
    """The events kept, narrowed by what sent them, what they are and are
    about, and when they arrived, newest first: an event log is read by time,
    so it is never ranked by a search."""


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
        Describe("The audit log narrowed to the chain it arrived in, which the reads it asked join; empty for none."),
    ]


def subject_words(provider: str, subject: str) -> str:
    """An event's subject in the words its provider's declaration reads it in."""

    spec = INBOUND.get(provider)
    return spec.worded(subject) if spec is not None else subject


def event_title(provider: str, event: str, subject: str) -> str:
    """An event named as its page names it: by its provider's label, its
    name, and its subject in its provider's words."""

    about = subject_words(provider, subject)
    return f"{provider_label(provider)} {event}" + (f" on {about}" if about else "")


class EventSearchDefinition(SearchDefinition):
    """An event found by search, named as its page names it."""

    @override
    def title(self, instance: Any) -> str:
        return event_title(instance.provider, instance.event, instance.subject)


def item_of(event: InboundEvent) -> dict[str, Any]:
    """``event`` as the list and a read of one answer it."""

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
        "audit": chain_url(chain_of(event.traceparent)),
    }


def _providers() -> list[tuple[str, str]]:
    """Each provider that tells HQ of events, by the name its pages give it."""

    return sorted(((name, provider_label(name)) for name in INBOUND), key=lambda each: each[1])


def _entry(provider: str, event: str) -> str:
    """The name ``event`` is declared by, before its action; its name before
    the last dot for one HQ does not take."""

    spec = INBOUND.get(provider)
    return (spec.declared(event) if spec is not None else "") or event.rpartition(".")[0] or event


def _event_names() -> list[tuple[str, str]]:
    """Each event kept, its actions as one, in its declaration's words."""

    named: dict[str, str] = {}
    for provider, event in InboundEvent.objects.order_by().values_list("provider", "event").distinct():
        entry, spec = _entry(provider, event), INBOUND.get(provider)
        if entry not in named:
            named[entry] = (
                str(words_and_tone(spec.named[entry])[0]) if spec and entry in spec.named else field_label(entry)
            )
    return sorted(named.items(), key=lambda each: each[1])


def _named(names: list[str]) -> Q:
    """The events of these names, each with any action after its name."""

    named = Q()
    for name in names:
        named |= Q(event=name) | Q(event__startswith=name + _ACTION_AFTER)
    return named


def _subjects() -> list[tuple[str, str]]:
    """Each subject an event was about, in its provider's words."""

    about = InboundEvent.objects.exclude(subject="").order_by().values_list("provider", "subject").distinct()
    worded = {subject: subject_words(provider, subject) for provider, subject in about}
    return sorted(worded.items(), key=lambda each: each[1])


def list_events(*, limit: int = 50) -> dict[str, Any]:
    """The events kept, newest first."""

    return page_of(guarded(InboundEvent.objects.all()), limit, each=item_of)


def get_event(identifier: int) -> dict[str, Any]:
    """One event by its id."""

    event = InboundEvent.objects.filter(pk=identifier).first()
    if event is None:
        raise RecordNotFound("HQ keeps no event by that id.")
    return item_of(event)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            INBOUND_EVENTS,
            "Events",
            "What providers and HQ's host told HQ happened, each delivery once, and the readings each made due, "
            "newest first: narrowed by provider, event, subject and when HQ received it.",
            Capability.READ,
            listing=ListRead(
                list_events,
                InboundEventQuery,
                InboundEventItem,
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
                        _subjects,
                        pattern=_SUBJECTS,
                        description="Only the events about these subjects, each as its provider names it "
                        "(`example/site`, a repository's full name), comma-separated; absent, every subject.",
                    ),
                    ListFilter("source", "Source", InboundSource.choices),
                    ListFilter("outcome", "Outcome", InboundOutcome.choices),
                    # An event found by the delivery id in its provider's log, asked by that id, never offered.
                    ListFilter(
                        "delivery",
                        "Delivery",
                        lambda: (),
                        lookup="delivery_id",
                        pattern=_DELIVERY,
                        description="Only the event of this delivery, by the provider's delivery id; "
                        "absent, every delivery.",
                    ),
                ),
                span=ListSpan("applied_at", "Received"),
            ),
            detail=DetailRead(get_event, InboundEventItem),
            identifier="id",
            identifier_type=RecordId,
            web_route="control_plane:events",
            # A delivery id pasted from the provider's log finds its event.
            search=EventSearchDefinition.of(
                InboundEvent,
                "pk",
                (),
                identifiers=("delivery_id",),
                badge_field="source",
                timestamp_field="applied_at",
            ),
        ),
    )
