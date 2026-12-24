"""The host's calendar sources: what the estate is due, and what happened.

Each reads what its domain already derived (the estate's ``Expiry`` facts, the
history's ``Moment`` lines) and only says it in calendar terms. Each is a
derivation, so a calendar a page draws is composed from stored answers: what
the estate is due is one answer whatever window is asked, and what happened is
one per window.
"""

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db.models import Case, Count, DateField, Value, When
from django.utils import timezone

from hq.domains.control_plane.provider_spec import expiry_phrase
from hq.platform.application.labels import dotted, lower_first
from hq.platform.application.routes import reverse
from hq.platform.application.url_query import with_query

from .calendar import CalendarEvent, CalendarSource
from .derivations import derivation
from .derived_inputs import ESTATE_READS, estate_variant
from .entity_links import entity_link
from .estate import Expiry, estate_reading
from .integration_specs import BEFORE_FIELD, SINCE_FIELD
from .ui import counted
lazy from .certificate_renewal import Certificate
lazy from .history import CONTAINERS, DEPLOYS, OUTSIDE_HQ, TOLD_BY, Moment, changes, external
lazy from .page_reads import here

# How many windows of one history source are kept current: the one the
# dashboard shows and the one last paged to.
WINDOWS = 2


def _whatever_window(_first: date, _last: date) -> tuple[Any, ...]:
    """What is due does not depend on the window asked: the calendar keeps
    what falls inside it."""

    return estate_variant()


# How long before a registration's expiry renewing it by hand belongs on the
# calendar, when the registrar does not renew it on its own.
REGISTRATION_NOTICE_DAYS = 30


def _window(first: date, last: date) -> tuple[datetime, datetime]:
    zone = timezone.get_current_timezone()
    return (
        datetime.combine(first, time.min, tzinfo=zone),
        datetime.combine(last + timedelta(days=1), time.min, tzinfo=zone),
    )


# ----- Estate -----------------------------------------------------------------


def estate_sources() -> tuple[CalendarSource, ...]:
    return (
        CalendarSource(
            id="estate.certificates",
            label="Certificates",
            events=certificate_events,
            description="When each certificate you renew is due, and any that expired.",
        ),
        CalendarSource(
            id="estate.registrations",
            label="Domain renewals",
            events=registration_events,
            description="When each domain's registration renews or runs out.",
            url=reverse("zones:index"),
        ),
    )


def _expiry_day(expiry: Expiry) -> date:
    return timezone.localtime(expiry.expires).date()


def _whose(expiry: Expiry, what: str) -> str:
    """What runs out, named with its subject: one domain has both a certificate
    and a registration, and its title alone tells them apart."""

    return f"{expiry.subject}'s {what}"


def _renewal_event(certificate: Certificate) -> CalendarEvent | None:
    """A certificate HQ renews: its renewal's window, from the day it opens to the day it expires."""

    if certificate.expires is None or certificate.opens is None:
        return None
    return CalendarEvent(
        id=f"certificate:{certificate.record.key}",
        title=f"Renew {certificate.name}'s certificate",
        starts=timezone.localtime(certificate.opens).date(),
        ends=timezone.localtime(certificate.expires).date() + timedelta(days=1),
        detail=expiry_phrase(certificate.expires),
        url=entity_link("resource", certificate.record.key).url,
    )


def _missed_event(expiry: Expiry) -> CalendarEvent:
    return CalendarEvent(
        id=f"certificate:{expiry.source}:{expiry.subject}",
        title=f"{_whose(expiry, 'certificate')} expires",
        starts=_expiry_day(expiry),
        detail=f"{expiry.source} renews it and has not yet",
        url=expiry.url,
    )


@derivation("calendar.certificates", reads=ESTATE_READS, vary=_whatever_window)
def certificate_events(_first: date, _last: date) -> tuple[CalendarEvent, ...]:
    """Only what needs a person: a certificate its issuer renews is silent until it misses that.

    A certificate HQ renews is its renewal's window (``certificate_renewal``).
    One its issuer did not renew in time is its expiry.
    """

    estate = estate_reading()
    renewals = (event for each in estate.renewals if (event := _renewal_event(each)) is not None)
    return (*renewals, *(_missed_event(expiry) for expiry in estate.missed))


def _registration_event(expiry: Expiry) -> CalendarEvent:
    ends = _expiry_day(expiry)
    if expiry.auto_renew:
        return CalendarEvent(
            id=f"registration:{expiry.subject}",
            title=f"{_whose(expiry, 'registration')} renews",
            starts=ends,
            detail="Auto-renews at the registrar",
            url=expiry.url,
        )
    return CalendarEvent(
        id=f"registration:{expiry.subject}",
        title=f"Renew {_whose(expiry, 'registration')}",
        starts=ends - timedelta(days=REGISTRATION_NOTICE_DAYS),
        ends=ends + timedelta(days=1),
        detail=str(
            dotted(
                f"Registration {lower_first(expiry.phrase)}",
                "" if expiry.auto_renew is False else "auto-renew not known",
            )
        ),
        url=expiry.url,
    )


@derivation("calendar.registrations", reads=ESTATE_READS, vary=_whatever_window)
def registration_events(_first: date, _last: date) -> tuple[CalendarEvent, ...]:
    """A registration that renews itself is a day; one that does not is a window."""

    return tuple(_registration_event(expiry) for expiry in estate_reading().registrations)


# ----- History ----------------------------------------------------------------


def history_sources() -> tuple[CalendarSource, ...]:
    """What happened, day by day. Unchecked until wanted: the day panel shows it."""

    deploys, containers, changes = (
        CalendarSource(
            id="history.deploys",
            label="Deploys",
            events=deploy_events,
            description="Each deploy GitHub recorded.",
            url=reverse("core:audit_list"),
            shown=False,
        ),
        CalendarSource(
            id="history.containers",
            label="Container starts",
            events=container_events,
            description="When each container was created, recreated or restarted.",
            url=reverse("control_plane:containers"),
            shown=False,
        ),
        CalendarSource(
            id="history.changes",
            label="HQ changes",
            events=change_events,
            description="Changes made in HQ, and changes HQ noticed that were made elsewhere.",
            url=reverse("core:audit_list"),
            shown=False,
        ),
    )
    told = ((deploys, TOLD_BY[DEPLOYS]), (containers, TOLD_BY[CONTAINERS]), (changes, ()))
    return tuple(source for source, tools in told if here(tools))


def _happened(first: date, last: date, source: str, key: Callable[[Moment], str]) -> tuple[CalendarEvent, ...]:
    """Each moment one history source holds in the window, as a finished event.

    ``key`` is the event's id, since what tells two moments of a source apart
    is the source's own: a deploy's page, or a container's name and start.
    """

    since, until = _window(first, last)
    return tuple(
        CalendarEvent(
            id=key(moment),
            title=moment.title,
            starts=moment.at,
            detail=moment.detail,
            url=moment.url,
            state="done",
        )
        for moment in external({source}, since=since, until=until)
    )


# What the controller's readings hold: deploys, and when each container started.
_READINGS = ("control_plane.ProviderInventory",)


# A deploy's end its event told lands before the read that holds it.
@derivation("calendar.deploys", reads=(*_READINGS, "control_plane.InboundFact"), ahead=WINDOWS)
def deploy_events(first: date, last: date) -> tuple[CalendarEvent, ...]:
    return _happened(first, last, DEPLOYS, lambda moment: f"deploy:{moment.url or moment.at.isoformat()}")


@derivation("calendar.containers", reads=_READINGS, ahead=WINDOWS)
def container_events(first: date, last: date) -> tuple[CalendarEvent, ...]:
    return _happened(first, last, CONTAINERS, lambda moment: f"container:{moment.title}:{moment.at.isoformat()}")


def _on_day(first: date, last: date) -> Case | Value:
    """The local day of the window a row was created on, found by halves:
    SQLite knows no timezone, and Django's own answer is a call into Python for each row."""

    if first == last:
        return Value(first, output_field=DateField())
    middle = first + (last - first) // 2
    return Case(
        When(created_at__lt=_window(first, middle)[1], then=_on_day(first, middle)),
        default=_on_day(middle + timedelta(days=1), last),
    )


@derivation("calendar.changes", reads=("core.AuditLog",), ahead=WINDOWS)
def change_events(first: date, last: date) -> tuple[CalendarEvent, ...]:
    """One line a day, by where the change was made: the day's history has the rest."""

    since, until = _window(first, last)
    # Counted where the rows are, so none is loaded.
    rows = changes(since, until - timedelta(microseconds=1)).annotate(day=_on_day(first, last)).order_by()
    per_day = rows.values_list("day", "source").annotate(count=Count("pk"))
    return tuple(
        CalendarEvent(
            id=f"changes:{where}:{day.isoformat()}",
            title=counted(
                count,
                "change made in HQ" if where != OUTSIDE_HQ else "change made elsewhere",
                "changes made in HQ" if where != OUTSIDE_HQ else "changes made elsewhere",
            ),
            starts=day,
            url=with_query(
                reverse("core:audit_list"),
                {SINCE_FIELD: day.isoformat(), BEFORE_FIELD: (day + timedelta(days=1)).isoformat(), "source": where},
            ),
            state="done",
        )
        for day, where, count in sorted(per_day)
    )
