"""The months behind the estate: each record, and the audit event that says it was made, dated to when and by whom.

The seed writes every record in one moment, so without this the audit log would
read as a single run by the system.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from django.contrib.auth import get_user_model

from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import DashboardConfiguration, DashboardMachine, ManagedResource
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.docs_index.services import AUDIT_TYPE as DOCS, SYNC as DOCUMENTATION_SYNC
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.domains.projects.services import sync_repositories
from hq.domains.receipts.models import Receipt
from hq.platform.application.security import JOB_INTERFACE, MCP_INTERFACE, internal_principal
from hq.platform.core.audit import audited_labels, record_event, stamped
from hq.platform.core.models import AgentDevice, AgentIdentity, AuditLog, LinkedAccount, ReleaseSnapshot

from . import doors, rehearsals
from .agents import AGENT
from .names import CONTAINERS, MACHINE, days_back, hexed, now, on
from .records import RUNBOOKS
from .work import ARCHIVED

# Each project: how many days ago it was started, and last edited.
PROJECTS = {
    "hq": (420, 1),
    "photo-library": (380, 3),
    "media-server": (340, 26),
    "self-hosted-git": (300, 12),
    "tailnet-hardening": (150, 8),
    "offsite-backups": (130, 2),
    ARCHIVED: (260, 5),
}
# The service each container serves, by the project that brought it.
BROUGHT = {"hq": "hq", "immich": "photo-library", "jellyfin": "media-server", "forgejo": "self-hosted-git"}
# When the machine was declared, before anything ran on it, and the agent first called.
MACHINE_DAYS = 425
AGENT_DAYS = 300
# The runbooks the agent mirrors: how many days ago each was first mirrored.
MIRRORED = {doc_id: written for doc_id, *_rest, written, _changed in RUNBOOKS}
SYNC = {"interface": MCP_INTERFACE, "actor": AGENT, "operation": DOCUMENTATION_SYNC}
# How many days ago the agent last sent the vault's whole list, past the age HQ takes it for current.
EXPORTED_DAYS = 19
# HQ's own scheduled work, which nobody asked for in the moment.
OWN = {"interface": JOB_INTERFACE, "actor": "system"}


def _resource_days(key: str) -> int:
    """A declaration dates from the project that brought its service, or the machine's first months."""

    if key == MACHINE:
        return MACHINE_DAYS
    for container, *_rest in CONTAINERS:
        if key.startswith(f"{container}-"):
            project = BROUGHT.get(container)
            return PROJECTS[project][0] if project else MACHINE_DAYS - 10
    return MACHINE_DAYS - 15


def _by_hand(create: str, edit: str, key: str):
    """Kept by hand in the browser: made on the ``create`` page, changed on the
    ``edit`` page of the record, whose address names it by ``key``."""

    def door(record, action):
        if action == AuditLog.Action.CREATED:
            return doors.stamp(doors.page(create))
        return doors.stamp(doors.page(edit, **{key: getattr(record, key)}))

    return door


def _signed_in(_record, _action):
    """Made by the sign-in, from the accounts the identity provider names."""

    return doors.stamp(doors.page(doors.SIGN_IN))


def _mirrored(_record, _action):
    """Mirrored by the agent from the vault, one call over MCP each."""

    return {"metadata": SYNC, "operation_id": doors.stamp(doors.mcp())["operation_id"]}


def _receipt_filed(receipt):
    """Minutes after the expense it is of, on whose page it was added."""

    return min(on(receipt.date, "expense", receipt.related_expense_id) + timedelta(minutes=4), now())


# Each kind the estate writes: its model, the door its rows came through
# (``None``: the one the step that writes it binds), and when a record of it
# was made and last changed. A record kept by hand with no operator to keep it
# is HQ's own (``OWN``).
KINDS = (
    (
        Project,
        _by_hand("projects:create", "projects:edit", "slug"),
        lambda p: (days_back(PROJECTS[p.slug][0], p.slug), days_back(PROJECTS[p.slug][1], p.slug)),
    ),
    (
        ManagedResource,
        _by_hand("control_plane:create", "control_plane:edit", "key"),
        lambda r: (days_back(_resource_days(r.key), r.key),) * 2,
    ),
    (
        ContentItem,
        _by_hand("content:create", "content:edit", "slug"),
        lambda c: (on(c.published_at - timedelta(days=3), c.slug), on(c.published_at, c.slug)),
    ),
    (Expense, _by_hand("expenses:create", "expenses:edit", "pk"), lambda e: (on(e.date, "expense", e.pk),) * 2),
    (Receipt, _by_hand("receipts:create", "receipts:edit", "pk"), lambda r: (_receipt_filed(r),) * 2),
    (Asset, _by_hand("assets:create", "assets:edit", "slug"), lambda a: (on(a.purchase_date, a.slug),) * 2),
    (
        Entry,
        _by_hand("calendar:entry_new", "calendar:entry_edit", "uid"),
        lambda e: (days_back(20 + int(hexed(e.title), 16) % 180, e.title),) * 2,
    ),
    # The dashboard's machine, shown from its edit page, and its settings page.
    (
        DashboardMachine,
        lambda placement, _action: doors.stamp(doors.page("control_plane:edit", key=placement.machine.key)),
        lambda p: (days_back(MACHINE_DAYS - 1, "dashboard"),) * 2,
    ),
    (
        DashboardConfiguration,
        lambda _configuration, _action: doors.stamp(doors.page("dashboard_glance_settings")),
        lambda c: (days_back(MACHINE_DAYS - 1, "dashboard settings"),) * 2,
    ),
    (LinkedAccount, _signed_in, lambda a: (days_back(MACHINE_DAYS, a.provider),) * 2),
    (
        DocumentationRecord,
        _mirrored,
        lambda d: (days_back(MIRRORED[d.doc_id], d.doc_id), on(d.last_reviewed, d.doc_id)),
    ),
    # Its first call names the door it was first seen through (``agents.seen``).
    (AgentIdentity, None, lambda a: (days_back(AGENT_DAYS, a.client_id),) * 2),
    # Its device, seen at its first call and approved the same day.
    (AgentDevice, None, lambda d: (days_back(AGENT_DAYS, d.identity.client_id),) * 2),
    # What HQ read of itself, kept by the sweep after each release went live.
    (ReleaseSnapshot, None, lambda s: (rehearsals.kept_at(s.commit),) * 2),
)


@contextmanager
def dated(owner=None) -> Iterator[None]:
    """Each audit event the block records about a record of ``KINDS``, written
    dated to when the record was made or last changed, and by whom.

    ``owner`` is the operator; without one, the database's first account is.
    """

    owner = owner or get_user_model().objects.order_by("pk").first()
    labels = audited_labels()
    kinds = {model: (labels[model], door, made) for model, door, made in KINDS}

    def stamp(record, action, object_type):
        if type(record) not in kinds or action not in (
            AuditLog.Action.CREATED,
            AuditLog.Action.UPDATED,
            AuditLog.Action.OBSERVED,
        ):
            return None
        label, door, made = kinds[type(record)]
        if object_type != label:
            return None
        created, changed = made(record)
        return {
            "created_at": created if action == AuditLog.Action.CREATED else changed,
            **_by(door, owner, record, action),
        }

    with stamped(stamp):
        yield


def settle():
    """Date every record the way its audit events are (``dated``)."""

    for model, _door, made in KINDS:
        _date(model, model.objects.all(), made)


def exported():
    """The vault's list of docs as the agent last sent it."""

    at = days_back(EXPORTED_DAYS, "docs export")
    with stamped(lambda *_: {"created_at": at, **_mirrored(None, None)}):
        record_event(action=AuditLog.Action.IMPORTED, type_label=DOCS, message="Updated the list of docs.")


def archived():
    """The project whose repository was archived since it was made, as the sweep that found it so left it."""

    at = days_back(PROJECTS[ARCHIVED][1], ARCHIVED)
    with doors.controller("sweep"), stamped(lambda *_: {"created_at": at}):
        sync_repositories(principal=internal_principal(doors.CONTROLLER))


def _by(door, owner, record, action):
    """Who wrote the row and through which door: the agent its own, everyone
    else the operator, through theirs."""

    if door is None:
        return {}
    if door is _mirrored:
        return door(record, action)
    if owner is None:
        return {"metadata": OWN}
    return {"user": owner, **door(record, action)}


def _date(model, records, made):
    """The record's own timestamps, where it keeps them."""

    fields = {field.name for field in model._meta.concrete_fields}
    for record in records:
        created, changed = made(record)
        stamped = {
            name: value
            for name, value in (
                ("created_at", created),
                ("updated_at", changed),
                ("first_seen", created),
                ("uploaded_at", created),
                ("taken_at", created),
            )
            if name in fields
        }
        if stamped:
            model.objects.filter(pk=record.pk).update(**stamped)
