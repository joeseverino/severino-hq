"""What the providers hold, and which of it HQ does not manage.

The controller fetches every record a provider holds on each pass, and this keeps
what HQ does not manage, so an operator can see what exists and adopt what HQ
should look after (docs/Architecture.md says why adopting changes nothing). It
is a cache and stays one: nothing reconciles from it, and HQ never becomes a
second copy of AdGuard.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, NotRequired, TypedDict

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field

from hq.domains.control_plane.bridge_names import FailureClass
from hq.domains.control_plane.connection_kinds import CONNECTION_KINDS
from hq.domains.control_plane.models import UNENDED, ManagedResource, ProviderConnection
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import (
    PROVIDERS,
    STORED_KINDS,
    observation,
    read_spec,
    record_spec,
    record_type,
    registry_label,
    reported_asks,
)
from hq.domains.control_plane.reading_parts import StoredPart, clean_refused_parts, refused_connections, refused_parts
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.core.attribution import continuing
from hq.platform.core.audit import CONNECTION_AUDIT_TYPE, record_event, say_on_delete
from hq.platform.core.digests import canonical
from hq.platform.core.models import AuditLog, UpstreamReading
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission

from .conditions import DEGRADED, DRIFTED, READY, REPORTED, holding, stamped
from .connections.credential_mint import parse_expiry, store_references
from .contracts import endpoint_has_private_parts
from .labels import prose
from .projection import projected
from .tables import Cell, Fact
from .tone import Phrase
from .ui import counted, ended
lazy from . import readings
lazy from .connections.credential_sight import READABLE, standing
lazy from .entity_links import entity_link, record_name
lazy from .facts import every_snapshot, inventory_records, stored_snapshot
lazy from .payload_words import SAID_WHOLE, STEP, changed_words, path_words, value_words
lazy from .projection import iso
lazy from .references import Kind
lazy from .resource_operations import read_since_change


def record_token(kind: str, identity: tuple[str, ...]) -> str:
    """A short, stable handle for one live record, safe to put in a URL.

    Derived rather than stored, since an unmanaged record exists only in the
    last sweep, and shared, so a page offering to adopt something computes the
    same handle the adoption looks it up by.
    """

    # Hashed rather than joined: an identity contains a DNS value, and a TXT
    # record's value is neither short nor URL-safe.
    return hashlib.sha256("\x1f".join((kind, *identity)).encode()).hexdigest()[:16]


def begin_pass(controller_id: str, *, whole: list[str]) -> None:
    """Note that ``controller_id``'s pass begins now, as it asks which
    readings are due, and the kinds on a clock of their own it was told to
    read in full: everything it reports before its next pass begins was read
    no earlier."""

    readings.record(_BEGUN + controller_id, {"whole": whole})


_BEGUN = "controller-pass."


def pass_began(controller_id: str) -> UpstreamReading | None:
    """When ``controller_id``'s pass began and what it noted then (``begin_pass``)."""

    return readings.stored(_BEGUN + controller_id)


def _read_at(controller_id: str) -> datetime:
    """When what ``controller_id`` reports now was read, at the latest: when
    its pass began, on HQ's clock, so no controller's clock is trusted. A report
    with no pass begun is read now."""

    began = pass_began(controller_id)
    return began.observed_at if began is not None else timezone.now()


@transaction.atomic
def record_inventory(
    payload: dict[str, Any], *, controller_id: str = "", asked: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Store one controller sweep, replacing whatever the last one said.

    Replaced rather than merged: merging would keep records since deleted, the
    one thing a staleness-aware cache must not do. A provider that could not be
    reached keeps its last records and when they were seen, so the data ages
    visibly instead of vanishing (``_record_report``). ``payload`` is the
    contract's ``Inventory``, which the bridge holds every sweep to first.
    What it writes of a kind joins the chain ``asked`` names for it, the
    creation context of the read that asked for the kind (``read_requests.askers``).
    """

    observed_at = _read_at(controller_id)
    stored = []
    summary: dict[str, dict[str, Any]] = {}
    # A reading since removed leaves its last snapshot, which every reader of
    # the stored snapshots would show as current.
    ProviderInventory.objects.exclude(kind__in=STORED_KINDS).delete()
    # Each member is read as the type the contract gives it.
    for kind, report in sorted(payload.items()):
        if (record := record_type(kind)) is None:
            # A controller ahead of this HQ. Ignored rather than rejected: the
            # rest of the sweep is still true, and refusing it would make a
            # controller upgrade take the whole inventory down.
            continue
        if report.get("carried"):
            if _record_carried(kind, report, controller_id, observed_at):
                stored.append(kind)
            continue
        with continuing((asked or {}).get(kind, "")):
            row = _record_report(kind, record, report, controller_id, observed_at)
        stored.append(kind)
        summary[kind] = _summary(row)

    # Adoption is not done here. A record in a domain HQ has been made
    # responsible for is HQ's, but which records those are is `zones`' to say,
    # and reaching for it from inside the sweep would make the two modules
    # import each other. `application.sweep` composes the pair instead.
    return {
        "ok": True,
        "recorded": stored,
        "observed_at": iso(observed_at),
        "kinds": summary,
    }


def _record_carried(kind: str, report: dict[str, Any], controller_id: str, observed_at: datetime) -> bool:
    """A kind on its own clock that was not due: whether there was anything
    to store.

    Nothing was asked of the provider, so what HQ holds is untouched. A refusal
    reported with it (the provider's allowance is spent) is an attempt, and is
    stored as one beside the records it could not replace.
    """

    parts = clean_refused_parts(kind, report.get("refused_parts"))
    if parts:
        ProviderInventory.objects.filter(kind=kind).update(
            refused_parts=parts, controller_id=controller_id, read_at=observed_at, updated_at=timezone.now()
        )
    return bool(parts)


@transaction.atomic
def keep(
    kind: str, key: str | tuple[str, ...], record: Mapping[str, Any], *, read_at: datetime, failed: str = ""
) -> None:
    """Store one subject's record of a reading kept per subject (one machine,
    one address, one login), named by its ``key`` field or fields, beside the
    others' records.

    ``failed`` is why this read did not answer. The row keeps the moment of
    the last read that did, and is unreadable only while none has, so one
    subject failing never hides the others' records.
    """

    reading = OBSERVATIONS[kind]
    found, refused = reading.record.clean([{**record, "read_at": read_at.isoformat()}])
    if refused:
        raise ValueError(f"A {kind} record is not the shape its reading declares.")
    fields = (key,) if isinstance(key, str) else key
    subject = tuple(found[0].get(field) for field in fields)
    row = ProviderInventory.objects.filter(kind=kind).first()
    if reading.from_last is not None:
        found = reading.from_last(row.records if row else (), found)
    others = [held for held in (row.records if row else ()) if tuple(held.get(field) for field in fields) != subject]
    answered = {"observed_at": read_at} if not failed else {}
    reachable = not failed or (row is not None and row.observed_at is not None)
    ProviderInventory.objects.update_or_create(
        kind=kind,
        defaults={
            "records": [*others, *found],
            "reachable": reachable,
            "error": failed[:500],
            "read_at": read_at,
            **answered,
        },
    )


def keep_stated(readings: Mapping[str, Mapping[str, Any]], *, read_at: datetime) -> None:
    """Keep each reading a run stated whose kind a run reads (``read_by``
    "run"), one record per machine, named by the machine's name in the run.

    A run states only of its own machines (``controller._hold_stated``), so
    a worker misstates only the machines of the runs it claims, and only the
    kinds a run reads. A record its kind's schema refuses is left out, never
    kept as a zero.
    """

    for machine, kinds in readings.items():
        for kind, records in kinds.items():
            reading = OBSERVATIONS.get(kind)
            if reading is None or reading.read_by != "run":
                continue
            for record in records:
                held = {**record, "machine": machine}
                if not reading.record.clean([held])[1]:
                    keep(kind, "machine", held, read_at=read_at)


def _record_report(
    kind: str, record: type[ObservationRecord], report: dict[str, Any], controller_id: str, observed_at: datetime
) -> ProviderInventory:
    """Store what the kind's schema keeps of its report, keeping the last
    records when the provider could not be reached, and log a change in
    records worth one."""

    reached = report["ok"]
    records, refused = record.clean(report["records"])
    error = report.get("error", "")
    if refused and not error:
        error = f"{counted(refused, 'record')} did not match the {kind} schema."
    # A refused read refuses every part; only a read that answered has some.
    parts = clean_refused_parts(kind, report.get("refused_parts")) if reached else []
    if reached:
        records = _from_last(kind, records) + _held_over(kind, parts)
    state = {
        "reachable": reached,
        "connected": not report.get("unconnected", False),
        "error": error[:500],
        "detail": report.get("detail", "")[:500] if not reached else "",
        "refusal": report.get("refusal", "") if not reached else "",
        "refused_parts": parts,
        "controller_id": controller_id,
        "read_at": observed_at,
    }
    seen = {"records": records, "observed_at": observed_at}
    before = _last_records(kind) if reached else None
    row, _ = ProviderInventory.objects.update_or_create(
        kind=kind,
        # An unreachable provider leaves the last sweep's records and the
        # moment it took them exactly where they were. "The credential is
        # missing" and "the provider is empty" are different facts: storing the
        # first as the second deletes what HQ knew about a host that never
        # changed, and every surface downstream says the containers are gone.
        defaults={**state, **(seen if reached else {})},
        # A failed first read stores neither records nor a moment:
        # observed_at is only ever a read that answered.
        create_defaults={**state, **(seen if reached else {})},
    )
    if before is not None:
        _record_change(row, before, records, controller_id)
    return row


def _from_last(kind: str, records: list[Any]) -> list[Any]:
    """The records with what their reading takes from the last stored ones
    (``ObservationSpec.from_last``); other kinds pay no query for it."""

    observation = OBSERVATIONS.get(kind)
    if observation is None or observation.from_last is None:
        return records
    return observation.from_last(_stored_records(kind) or (), records)


def _held_over(kind: str, parts: list[StoredPart]) -> list[Any]:
    """The last records of each connection refused while another answered: what
    a refused connection holds is unread, never gone."""

    refused = refused_connections(parts)
    return (
        [record for record in _stored_records(kind) or () if record.get("connection_ref") in refused] if refused else []
    )


def _stored_records(kind: str) -> list[Any] | None:
    return ProviderInventory.objects.filter(kind=kind).values_list("records", flat=True).first()


def _last_records(kind: str) -> list[Any] | None:
    """The last records of a kind whose changes are worth a moment on the
    history (see ``_record_change``); other kinds pay no query for it."""

    provider = PROVIDERS.get(kind)
    if provider is None or not provider.sweeps:
        return None
    return _stored_records(kind)


READING_AUDIT_TYPE = "Reading"


def _record_change(row: ProviderInventory, before: list[Any], after: list[Any], controller_id: str) -> None:
    """A reading's records changed between two sweeps: the moment, for the history.

    Readings keep only their latest records, so without this a DNS record or a
    policy edited outside HQ changes nothing anyone can point at in time. How
    records compare is docs/Derived-Facts.md#history. Counts only, never
    the records: a policy document in the log is a second copy of it.
    """

    provider = PROVIDERS.get(row.kind)
    if provider is None or not provider.sweeps:
        return

    def canonical(records: list[Any]) -> set[str]:
        found = set()
        for record in records or ():
            spec = record_spec(row.kind, record)
            if spec is not None:
                found.add(json.dumps(spec, sort_keys=True, default=str))
        return found

    old, new = canonical(before), canonical(after)
    if old == new:
        return
    added, gone = len(new - old), len(old - new)
    parts = [counted(added, "record new or changed", "records new or changed")] if added else []
    parts += [counted(gone, "record gone", "records gone")] if gone else []
    record_event(
        action=AuditLog.Action.OBSERVED,
        obj=row,
        type_label=READING_AUDIT_TYPE,
        message=f"{registry_label(row.kind)} changed: {', '.join(parts)}",
        metadata={"kind": row.kind, "controller_id": controller_id, "new": added, "gone": gone},
        name=f"{registry_label(row.kind)} at the provider",
    )


def _summary(row: ProviderInventory) -> dict[str, Any]:
    """One kind as the sweep's own summary says it: its state in credential
    sight's words, its record count, and each part refused."""

    found = standing(row.kind, row)
    return {
        "state": found.state,
        "label": found.label,
        "records": len(row.records or ()) if row.connected and row.reachable else None,
        "refused_parts": [refused.phrase for refused in refused_parts(row)],
    }


def confirm_observed(payload: dict[str, Any]) -> int:
    """Mark every declaration the sweep just listed as seen, and confirm the ones still matching as observed.

    Nothing else records an unchanged declaration as observed. A drifted one is
    never called observed, which would hide the difference.
    """

    seen = timezone.now()
    confirmed = 0
    unchanged: list[Any] = []
    for kind, report in payload.items():
        if kind not in PROVIDERS or not report["ok"]:
            continue
        live = _live_specs(kind, report["records"])
        if not live:
            continue
        for resource in ManagedResource.objects.filter(kind=kind, enabled=True):
            found, record = live.get(record_identity(kind, resource.spec), (None, None))
            if found is None:
                continue
            # One whose observation changed is saved, so the change is audited
            # and indexed; the rest take the moment in one statement for the
            # whole sweep, with no save, no event and nothing to index.
            matches, saved = _held_to(resource, found, record, seen)
            if not saved:
                unchanged.append(resource.pk)
            confirmed += matches
    if unchanged:
        ManagedResource.objects.filter(pk__in=unchanged).update(last_observed_at=seen)
    return confirmed


def observe_last_read(resource: ManagedResource) -> None:
    """Hold a declaration to its kind's last read now, as the sweep that read
    it would have, rather than at the next one.

    Every write of a declaration passes here (``infrastructure._save``): one
    copied from that read matches it from the moment it is written, and one
    switched on is never judged by when it was seen before it was off. A read
    from before HQ's own change of the record is no evidence of it, and one
    whose record matched until this write differs by what the write asks.
    """

    identity = record_identity(resource.kind, resource.spec)
    for snapshot, record in inventory_records(resource.kind):
        found = record_spec(resource.kind, record)
        if found is None or record_identity(resource.kind, found) != identity:
            continue
        last = resource.last_observed_at
        seen_as_asked = last is not None and last >= snapshot.observed_at and not _differed(resource)
        if (seen_as_asked and _differences(resource.kind, resource.spec, found)) or not read_since_change(resource):
            return
        seen = max(last or snapshot.observed_at, snapshot.observed_at)
        if not _held_to(resource, found, record, seen)[1]:
            resource.last_observed_at = seen
            ManagedResource.objects.filter(pk=resource.pk).update(last_observed_at=seen)
        return


def _differed(resource: ManagedResource) -> bool:
    """Whether the last read that listed a declaration found it differing."""

    return any(each["type"] == DRIFTED or each.get("reason") == REPORTED for each in holding(resource.conditions))


def _held_to(resource: ManagedResource, found: dict[str, Any], record: Any, seen: datetime) -> tuple[bool, bool]:
    """Record what one read found of a declaration: whether it matches, and
    whether the row was saved."""

    observed = observation(resource.kind, found, record)
    if drift := _differences(resource.kind, resource.spec, found):
        _record_drift(resource, drift, observed)
        return False, False
    return True, _observe(resource, observed, seen)


# What a record found exactly as HQ set it says of itself.
MATCHES = "Matches HQ's config."


def _live_specs(kind: str, records: list[Any]) -> dict[tuple[str, ...], tuple[dict[str, Any], Any]]:
    """Each live record, and the spec a declaration of it would hold, by identity."""

    live = {}
    for record in records:
        spec = record_spec(kind, record)
        if spec is not None:
            live[record_identity(kind, spec)] = (spec, record)
    return live


def _observe(resource: ManagedResource, status: dict[str, Any], seen: datetime) -> bool:
    """Save what the sweep found when it differs from what is stored; whether it did."""

    conditions = stamped(
        resource.conditions,
        [
            {
                "type": READY,
                "status": True,
                "reason": "Observed",
                "message": MATCHES,
            }
        ],
        seen,
    )
    if (
        resource.observed_generation == resource.generation
        and resource.status == status
        and resource.conditions == conditions
    ):
        return False
    resource.observed_generation = resource.generation
    resource.last_observed_at = seen
    resource.status = status
    resource.conditions = conditions
    resource.save(
        update_fields=[
            "observed_generation",
            "last_observed_at",
            "status",
            "conditions",
        ]
    )
    return True


@projected
def _listed(kind: str) -> frozenset[tuple[str, ...]]:
    row = stored_snapshot(kind)
    return frozenset(_live_specs(kind, row.records)) if row is not None else frozenset()


def still_listed(resource: ManagedResource) -> bool:
    """Whether HQ's stored list of its kind holds the record ``resource``
    declares: one kept for a refused connection was not read, never missing."""

    return record_identity(resource.kind, resource.spec) in _listed(resource.kind)


def retire_departed(payload: dict[str, Any]) -> list[str]:
    """Forget declarations a complete listing of their part of the estate no
    longer holds, for each kind a sweep lists whole (``listed_whole``), and
    every declaration of a kind no admitted provider declares.

    A container's listing includes stopped ones, so one missing from it was
    deleted, not stopped; HQ cannot create it again (its compose file defines
    it), so its declaration could never be met. A unit missing from the unit
    reading left the release. The sweep that adopts what appears forgets what
    departs, and one that returns under its name is adopted again.
    """

    # A kind no admitted adapter declares any more is read by nothing, so its
    # declarations go with the adapter that retired it.
    retired = [
        resource.key
        for resource in ManagedResource.objects.exclude(kind__in=tuple(PROVIDERS))
        if _forget(resource, f"no admitted provider declares {resource.kind}")
    ]
    for kind, provider in PROVIDERS.items():
        report = payload.get(kind)
        part = provider.listed_whole
        if part is None or report is None or not report["ok"] or report.get("refused_parts") or not report["records"]:
            continue
        specs = [record_spec(kind, record) for record in report["records"]]
        if None in specs:
            # A listing with a record HQ cannot read is not known to be
            # complete, and only a complete one may say a record is gone.
            continue
        listed = {record_identity(kind, spec) for spec in specs if spec is not None}
        parts = {part(spec) for spec in specs if spec is not None}
        for resource in ManagedResource.objects.filter(kind=kind):
            # Only parts this sweep listed: an unreachable machine lists
            # nothing and retires nothing.
            within = part(resource.spec)
            if within is None or within not in parts or record_identity(kind, resource.spec) in listed:
                continue
            if _forget(resource, "no longer on its machine"):
                retired.append(resource.key)
    return retired


def _forget(resource: ManagedResource, why: str) -> bool:
    """Delete a declaration and its finished operations, each act already in
    the audit log, unless one is still queued or running: it keeps the
    declaration until it ends."""

    operations = resource.operations.all()
    if operations.filter(state__in=UNENDED).exists():
        return False
    operations.delete()
    say_on_delete(resource, f"Forgot {record_name(resource.kind, resource.spec, resource.key)}: {why}")
    resource.delete()
    return True


def live_spec(kind: str, spec: dict[str, Any]) -> dict[str, Any] | None:
    """What the last sweep found for the record ``spec`` declares, as a spec."""

    identity = record_identity(kind, spec)
    for _snapshot, record in inventory_records(kind):
        found = record_spec(kind, record)
        if found is not None and record_identity(kind, found) == identity:
            return found
    return None


def read_as(kind: str, replaced: dict[str, Any], current: dict[str, Any]) -> bool:
    """Whether the last read found the record as ``replaced`` declares it, by
    the comparison rule (``_differences``), or found none where ``replaced`` is
    empty, the copy of a record not yet made, which ``current`` declares."""

    found = live_spec(kind, replaced or current)
    if not replaced:
        return found is None
    return found is not None and not _differences(kind, replaced, found)


def reads_since(kind: Any, moment: Any) -> QuerySet[ProviderInventory]:
    """The read of ``kind`` that answered at or after ``moment``, if one did;
    either may be an outer reference, for a query over many."""

    return ProviderInventory.objects.filter(kind=kind, observed_at__gte=moment)


def read_after(kind: str, moment: datetime) -> bool:
    """Whether a read of ``kind`` answered after ``moment``. Strictly after: a
    read whose pass began at that moment may have listed the state before it."""

    return ProviderInventory.objects.filter(kind=kind, observed_at__gt=moment).exists()


def tried_since(moment: Any) -> QuerySet[ProviderInventory]:
    """Every kind whose provider was asked at or after ``moment``, answered or
    not; ``moment`` may be an outer reference."""

    return ProviderInventory.objects.filter(read_at__gte=moment)


def strike_removed(kind: str, spec: dict[str, Any]) -> None:
    """Take a record HQ has removed at its provider off the kind's stored list.

    The list was read before the removal, and a kind on its own clock keeps it
    until its next read. Every reader of a stored list (adoption, the live but
    not managed lists, accepting what was found) would otherwise take the
    record for live, and the next sweep would adopt it back. The moment it was
    read stays as it was: the rest of the list is no newer.
    """

    identity = record_identity(kind, spec)
    snapshot = ProviderInventory.objects.select_for_update().filter(kind=kind).first()
    if not identity or snapshot is None:
        return
    kept = [record for record in snapshot.records if not _is_record(kind, record, identity)]
    if len(kept) != len(snapshot.records):
        ProviderInventory.objects.filter(kind=kind).update(records=kept)


def _is_record(kind: str, record: Any, identity: tuple[str, ...]) -> bool:
    found = record_spec(kind, record) if isinstance(record, dict) else None
    return found is not None and record_identity(kind, found) == identity


def _differences(kind: str, declared: dict[str, Any], found: dict[str, Any]) -> tuple[tuple[str, Any, Any], ...]:
    """``(field, asked for, found)`` for every field the live record contradicts.

    The comparison rule above, returning what it saw rather than only whether
    it saw anything, so "do these match" and "how do they differ" cannot
    disagree.
    """

    unobservable = PROVIDERS[kind].uncompared_fields
    return tuple(
        (field, value, found.get(field, ""))
        for field, value in {**declared, **reported_asks(kind)}.items()
        if field in found and field not in unobservable and _text(found.get(field, "")) != _text(value)
    )


def _text(value: Any) -> str:
    """One value as a string, with line endings settled.

    A browser submits a textarea as CRLF and every provider returns LF, so a
    multi-line field saved through a form differs from the identical document
    read back: byte for byte the same but for the line endings.
    """

    text = str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text
    return _canonical_document(text)


def _canonical_document(text: str) -> str:
    """A JSON document reduced to what it says, so layout is not a difference.

    HQ stores a document such as the tailnet policy minified, and the provider
    hands it back pretty-printed, so compared as text a policy would read as
    drifted from the moment it was applied. Anything but a JSON object or array,
    a HuJSON policy with comments included, is compared as the text it is,
    which errs towards reporting a difference.
    """

    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return text
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return text
    return canonical(parsed)


def _record_drift(resource: ManagedResource, drift: tuple[tuple[str, Any, Any], ...], status: dict[str, Any]) -> None:
    """Say what the sweep found instead, rather than leaving the last good word.

    Named field by field, since which side is wrong is the operator's to
    decide.
    """

    # ``Drifted`` asserted true, not ``Ready`` asserted false. A condition here
    # is a fact that holds, and ``resource_health`` reads only the ones that do
    # so a false Ready is not the opposite of a true one, it is a condition
    # nothing looks at.
    # Stamped, so the drift keeps the moment it was first seen however many
    # sweeps find it again: that is what lets a finding say what happened then.
    conditions = stamped(resource.conditions, [_difference_condition(resource.kind, drift)])
    if (conditions, status) == (resource.conditions, resource.status):
        return
    resource.conditions, resource.status = conditions, status
    resource.save(update_fields=["conditions", "status"])


def _difference_condition(kind: str, drift: tuple[tuple[str, Any, Any], ...]) -> dict[str, Any]:
    """The condition a difference raises: changed outside HQ, or the thing's own report.

    A field its kind marks as reported (``ProviderSpec.reported_fields``) holds
    what the thing says about itself, so a difference there is a problem in
    those words and nobody changed anything. Any other differing field is a
    change made outside HQ, and names every field that differs.
    """

    provider = PROVIDERS[kind]
    reported = [live for field, _, live in drift if field in provider.reported_fields]
    if reported and len(reported) == len(drift):
        return {
            "type": DEGRADED,
            "status": True,
            "reason": REPORTED,
            "message": prose(*(ended(value_words(said)) for said in reported)),
        }
    schema = provider.schema()
    return {
        "type": DRIFTED,
        "status": True,
        "reason": DRIFTED,
        "message": prose(*(_difference_phrase(field, asked, live, schema) for field, asked, live in drift)),
    }


# Past this, a value is named rather than repeated: a condition's message is
# read in a table cell.
_QUOTABLE = 120


def _difference_phrase(field: str, asked: Any, live: Any, schema: Mapping[str, Any]) -> str:
    """One field's disagreement: its one short value now and as HQ set it,
    else what changed inside it by name."""

    label = path_words((field,), schema)
    rows = changed_words({field: asked}, {field: live}, schema=schema)
    if (
        len(rows) == 1
        and (row := rows[0]).change in ("changed", "cleared")
        and not row.redacted
        and max(len(row.before), len(row.after)) <= _QUOTABLE
    ):
        return f"{row.label} is now {ended(row.after or 'blank')} HQ set it to {ended(row.before or 'blank')}"
    # A row of the field's own is its whole value moving, which no name inside it says.
    if not rows or any(row.label == label for row in rows):
        return f"{label} changed outside HQ."
    inside = [f"{row.label.removeprefix(label + STEP)} {row.change}" for row in rows]
    if len(inside) > SAID_WHOLE:
        inside[SAID_WHOLE:] = [f"and {len(inside) - SAID_WHOLE} more"]
    return ended(f"{label} changed outside HQ: {', '.join(inside)}")


@transaction.atomic
def record_step_failures(payload: list[dict[str, Any]], *, admitted: Admitted) -> dict[str, Any]:
    """Store the work one pass could not finish, against the connection it used.

    Reported at the end of a pass and written onto the rows the sweep wrote at
    the start of it, so a failure that happened after the sweep still lands on
    the right connection.
    """

    controller_id = admission(admitted).controller_id
    by_ref: dict[str, list[dict[str, str]]] = {}
    for item in payload:
        subject = item["subject"].strip()
        step = item["step"].strip()
        # A failure naming no connection or no step has no row to stand on.
        if not subject or not step:
            continue
        by_ref.setdefault(subject, []).append({"step": step[:200], "reason": item["reason"][:120]})
    updated = 0
    # Every connection this controller carries is written, those with nothing
    # to report included: a pass that cleared a failure has to be able to say
    # so, or the last one would stand forever.
    for connection in ProviderConnection.objects.filter(controller_id=controller_id):
        failing = by_ref.get(connection.connection_ref, [])
        if connection.failing_steps == failing:
            continue
        connection.failing_steps = failing
        connection.save(update_fields=["failing_steps"])
        updated += 1
    return {"ok": True, "updated": updated}


@transaction.atomic
def record_connections(payload: list[dict[str, Any]], *, admitted: Admitted) -> dict[str, Any]:
    """Store what one controller can currently reach, replacing its last answer.

    Held as an observation rather than a list, so a credential revoked in
    1Password stops being offered on the next sweep. Scoped to the controller
    that reported it; a report that carries none marks the rows it held rather
    than removing them (``ProviderConnection.unreported_at``). A connection of
    a provider HQ declares none of is for nothing HQ does, so it is not kept.
    """

    controller_id = admission(admitted).controller_id
    observed_at = _read_at(controller_id)
    stored = []
    for connection in payload:
        connection_ref = connection["connection_ref"].strip()
        if not connection_ref or connection["provider"] not in CONNECTION_KINDS:
            continue
        endpoint = connection["endpoint"][:500]
        if endpoint and endpoint_has_private_parts(endpoint):
            raise ValueError(f"Connection {connection_ref!r} endpoint contains private URL parts.")
        if connection.get("carried"):
            # Reported without being asked again, because HQ said its last
            # answer was recent and good. The probe's result and time are kept,
            # so the page says when it was last really checked; the report is
            # this pass's. A connection HQ has never seen answer cannot be
            # carried.
            carried = ProviderConnection.objects.filter(
                controller_id=controller_id, connection_ref=connection_ref
            ).update(
                provider=connection["provider"],
                endpoint=endpoint,
                manages=connection["manages"],
                store=store_references(connection.get("store")),
                reported_at=observed_at,
                unreported_at=None,
            )
            if carried:
                stored.append(connection_ref)
                continue
        before = (
            ProviderConnection.objects.filter(controller_id=controller_id, connection_ref=connection_ref)
            .values_list("reachable", "probed", "manages")
            .first()
        )
        row, _ = ProviderConnection.objects.update_or_create(
            controller_id=controller_id,
            connection_ref=connection_ref,
            defaults={
                "provider": connection["provider"],
                "endpoint": endpoint,
                "reaches": [name for name in connection["reaches"] if name],
                "reachable": connection["ok"],
                "probed": connection["probed"],
                "detail": connection["detail"][:500],
                "cause": connection.get("cause", "")[:500],
                # Why a probe failed is kept only for one that did.
                "failure": "" if connection["ok"] else connection.get("failure", ""),
                "manages": connection["manages"],
                "expires_at": parse_expiry(connection.get("expires_at")),
                "store": store_references(connection.get("store")),
                "observed_at": observed_at,
                "reported_at": observed_at,
                "unreported_at": None,
            },
        )
        # The row carries when it was last checked; the audit log carries changes.
        if before is None or before[:2] != (row.reachable, row.probed):
            _record_probe(row)
        if (before[2] if before else False) != row.manages:
            _record_manages(row)
        stored.append(connection_ref)
    held = ProviderConnection.objects.filter(controller_id=controller_id)
    if stored:
        held.exclude(connection_ref__in=stored).delete()
    else:
        # A report with nothing in it keeps what this controller held, marked,
        # so the loss stays visible until a report carries a connection again.
        # Dated by the first such report: later empty ones leave it alone.
        held.filter(unreported_at__isnull=True).update(
            unreported_at=observed_at,
            reachable=False,
            failure="",
            detail="Not in HQ's last read.",
            cause="",
        )
    return {
        "ok": True,
        "recorded": sorted(stored),
        "observed_at": iso(observed_at),
    }


def _record_probe(row: ProviderConnection) -> None:
    """A routine event for a connection first seen, or whose probe outcome changed."""

    if not row.probed:
        outcome = "not probed"
    elif row.reachable:
        outcome = "reachable"
    else:
        outcome = "unreachable"
    record_event(
        action=AuditLog.Action.OBSERVED,
        obj=row,
        type_label=CONNECTION_AUDIT_TYPE,
        message=f"Probed, {outcome}",
        metadata={"controller_id": row.controller_id, "provider": row.provider},
        connection=row.connection_ref,
        name=entity_link(Kind.CONNECTION, row.connection_ref).label,
    )


def _record_manages(row: ProviderConnection) -> None:
    """Whether a connection may make records managed. Kept, never pruned."""

    # A provider's own setting, as a read found it, which no row's signal writes.
    # ast-grep-ignore: row-change-recorded-by-its-signal
    record_event(
        action=AuditLog.Action.SETTINGS_CHANGED,
        obj=row,
        type_label=CONNECTION_AUDIT_TYPE,
        message="Allowed to manage its records" if row.manages else "Set to observe only",
        metadata={"controller_id": row.controller_id, "provider": row.provider},
        connection=row.connection_ref,
        name=entity_link(Kind.CONNECTION, row.connection_ref).label,
    )


def service_hostnames(kind: str, spec: dict[str, Any]) -> tuple[str, ...]:
    """The hostnames a spec claims, normalized.

    The same function the providers use for the service view, so a name here
    means exactly what "the same service" means everywhere else.
    """

    provider = PROVIDERS[kind]
    if (hostnames := provider.hostnames) is None:
        return ()
    names = read_spec(
        kind, spec, lambda declared: tuple(sorted(normalized_hostname(name) for name in hostnames(declared)))
    )
    return names or ()


def record_identity(kind: str, spec: dict[str, Any]) -> tuple[str, ...]:
    """What makes a live record and a declaration the same thing.

    Falls back to the hostnames, which suffices for a provider with one record
    per name. A provider that can hold several records
    for a single name says so itself (see ``ProviderSpec.identity``) because
    hostname identity would silently merge them and adopt whichever the provider
    listed first.
    """

    provider = PROVIDERS[kind]
    if (identity := provider.identity) is not None:
        return read_spec(kind, spec, lambda declared: tuple(identity(declared))) or ()
    return service_hostnames(kind, spec)


def inventory_state() -> tuple[dict[str, Any], ...]:
    """Each provider's last sweep, for a surface that has to say how stale it is."""

    found = []
    # A kind no connection could read is not a reading of zero.
    for snapshot in (row for row in every_snapshot() if row.connected):
        seen = standing(snapshot.kind, snapshot)
        found.append(
            {
                "kind": snapshot.kind,
                "label": registry_label(snapshot.kind),
                "count": len(snapshot.records),
                "read": seen.read,
                "error": snapshot.error,
                "detail": snapshot.detail,
                "age": seen.age,
                "state": seen.state,
                # Its state in its tone, none while it reads.
                "state_label": Phrase(seen.label, "" if seen.state == READABLE else seen.tone),
                # What a hover over it says: the parts it was refused, else why it could not be read.
                "tip": get_text_list([refused.phrase for refused in refused_parts(snapshot)], "and")
                if seen.read
                else snapshot.error,
            }
        )
    return tuple(found)


def sweep_facts(sweeps: Iterable[Mapping[str, Any]]) -> tuple[Fact, ...]:
    """Each provider's last sweep (``inventory_state``): what it counted and how old that is, or how its read stands."""

    found = []
    for sweep in sweeps:
        stands = sweep["state_label"]
        count = f"{sweep['count']:,} read" if stands.tone else sweep["count"]
        read = Cell.reading(at=sweep["age"].observed_at)
        if not sweep["read"]:
            found.append(Fact(sweep["label"], stands, tip=sweep["tip"]))
        elif stands.tone:
            found.append(Fact(sweep["label"], stands, (count, read), tip=sweep["tip"]))
        else:
            found.append(Fact(sweep["label"], count, read, tip=sweep["tip"]))
    return tuple(found)


@MESSAGE
class ConnectionRecord(TypedDict):
    """One connection the controller carries and what its probe found."""

    connection_ref: str
    provider: str
    endpoint: str
    manages: bool
    probed: bool
    ok: bool
    detail: str
    """What the probe found, or HQ's words for why it failed."""
    cause: NotRequired[str]
    """A failed probe's cause in its own text, kept apart from the detail; empty for none."""
    reaches: list[str]
    failure: NotRequired[FailureClass]
    carried: NotRequired[bool]
    expires_at: NotRequired[str]
    """Credential expiry the probe read, when it read one."""
    store: NotRequired[Annotated[Any, Field(json_schema_extra={"x-go-type": "any"})]]
    """Where the connection's credentials are stored, as connection_env reports it."""


@MESSAGE
class StepFailure(TypedDict):
    """Work one pass could not finish; subject is the connection ref it used."""

    step: str
    subject: str
    reason: str
