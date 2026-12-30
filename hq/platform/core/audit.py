"""
Audit helpers.

Every domain model is registered via ``register_audit(Model, type_label)``.
post_save / post_delete signals then write to AuditLog, attributing the change
to whoever the request being answered signed in (``request.context``).
"""

import json
import pickle
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache, partial
from logging import getLogger
from typing import TYPE_CHECKING, Any, Literal, TypedDict, Unpack, overload
from uuid import UUID

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models.signals import post_delete, post_init, post_save
from django.dispatch import receiver
from django.utils.text import Truncator
lazy from django.apps import apps
lazy from django.db.models import Q, QuerySet
lazy from django.db.models.expressions import RawSQL
lazy from django.utils import timezone

from hq.platform.application.payload_words import changed_words
from hq.platform.application.request import context as request_context
from hq.platform.core.demo_mode import stored_values
lazy from hq.platform.application import derivations
lazy from hq.platform.application.doors import Attribution
lazy from hq.platform.application.labels import capfirst, plural
lazy from hq.platform.application.private_fields import private_in
lazy from hq.platform.application.references import Kind, Reference, reference_to
lazy from hq.platform.application.request.identity import signed_in

from . import database, speculation, tracing
from .attribution import OperationContext, bound
from .audit_words import REDACTED, changes_said, who
from .facets import Facet, Timing, as_metadata as facet_metadata
from .models import AuditLog, object_type_label
from .sqlite.base import Stale

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.db.models import Model

logger = getLogger("severino.audit")

_AUDITED_MODELS: dict[type[Model], str] = {}


# What each registered model's rows are about, where that is not the row itself.
_SUBJECTS: dict[type[Model], Callable[[Any], Reference]] = {}
# What a person calls an instance of a registered model, where its str() is a key.
_NAMES: dict[type[Model], Callable[[Any], str]] = {}
# The connection a registered model's rows went through, where it names one.
_CONNECTIONS: dict[type[Model], Callable[[Any], str]] = {}
_connection_context: ContextVar[str] = ContextVar("hq_audit_connection", default="")
# A seed's say in the rows it causes: when each happened and who did it.
type Stamp = Callable[[Model | None, str, str], dict[str, Any] | None]
_stamp_context: ContextVar[Stamp | None] = ContextVar("hq_audit_stamp", default=None)
# The tallies open around work that answers for the rows it writes; each row
# recorded counts in every one open (``tallied``).
_tallies: ContextVar[tuple[list[AuditLog], ...]] = ContextVar("hq_audit_tallies", default=())

# What the log calls an ask for a fresh reading, recorded as it is asked. It
# changes nothing HQ manages, so the log leaves it out until asked. What HQ
# asks of itself leaves no row.
READ_REQUEST_AUDIT_TYPE = "Read request"
# The object type of an event about one connection.
CONNECTION_AUDIT_TYPE = "Connection"
# That of an event about work the controller does.
OPERATION_AUDIT_TYPE = "Infrastructure operation"

# That of an event about what HQ kept of one of its releases.
SNAPSHOT_AUDIT_TYPE = "Release snapshot"

# Machine records of HQ looking, as (action, object type). The only events
# `prune_routine` removes, after SEVERINO_AUDIT_ROUTINE_DAYS.
ROUTINE_EVENTS: frozenset[tuple[str, str]] = frozenset(
    (AuditLog.Action.OBSERVED, looked)
    for looked in (CONNECTION_AUDIT_TYPE, OPERATION_AUDIT_TYPE, SNAPSHOT_AUDIT_TYPE, "Background job")
)
# The security record: people, access and change. Never pruned.
SECURITY_ACTIONS: frozenset[str] = frozenset(
    {
        AuditLog.Action.CREATED,
        AuditLog.Action.UPDATED,
        AuditLog.Action.DELETED,
        AuditLog.Action.LOGIN,
        AuditLog.Action.LOGOUT,
        AuditLog.Action.LOGIN_FAILED,
        AuditLog.Action.UPLOADED,
        AuditLog.Action.EXPORTED,
        AuditLog.Action.IMPORTED,
        AuditLog.Action.DONE,
        AuditLog.Action.PROBLEM_FOUND,
        AuditLog.Action.FAILED,
        AuditLog.Action.SETTINGS_CHANGED,
        AuditLog.Action.VIEWED,
        AuditLog.Action.DENIED,
    }
)
if {action for action, _ in ROUTINE_EVENTS} & SECURITY_ACTIONS:
    raise ValueError("A security action is listed as routine.")


# What a value looks like in the log. Audit rows are JSON, so a Decimal, date
# or UUID has to be a string first: left as it is, the row fails to write and
# `record_event` swallows it.
VALUE_CHARS = 200


def _readable(value):
    """A value as the diff compares it. A record or list is copied whole as
    JSON, so a change anywhere in it is seen, and said in words only once it is
    known to have moved.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value if not isinstance(value, str) else value[:VALUE_CHARS]
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.loads(json.dumps(value, cls=DjangoJSONEncoder))
        except TypeError, ValueError:  # noqa: S110 - a value JSON cannot hold is kept as its text below
            pass
    return str(value)[:VALUE_CHARS]


def _inner_changes(before, after) -> dict[str, list[str]]:
    """A record or list that moved, as each value in it that moved, in words,
    by where it is inside the field ("" for the field as a whole).
    """
    return {
        row.label: [Truncator(row.before).chars(VALUE_CHARS), Truncator(row.after).chars(VALUE_CHARS)]
        for row in changed_words(before, after)
    }


# Types whose values cannot change in place. Holding one is the same as
# holding what it looked like, so its conversion waits for a save. Matched on
# the exact type: a subclass may carry state of its own.
_IMMUTABLE: frozenset[type[Model]] = frozenset(
    {type(None), bool, int, float, str, Decimal, date, datetime, time, timedelta, UUID}
)

# Names the audit receivers of one model, so they can be found on the signal.
AUDIT_DISPATCH_UID = "hq.audit"
_SIGNALS = (post_init, post_save, post_delete)


def _tracked(model) -> tuple[str, ...]:
    """The attribute names a model's audit diff compares, in field order.

    `auto_now` fields move on every save by definition, so including them
    would mean no save is ever a no-op.
    """
    return tuple(field.attname for field in model._meta.concrete_fields if not getattr(field, "auto_now", False))


@cache
def _derived(model: type[Model]) -> frozenset[str]:
    """The fields of ``model`` nobody sets: each HQ keeps for its own use (a
    digest, a generation, a lease, a name copied beside its reference) says
    ``editable=False`` where it is declared, and Django says it of a column the
    database generates. What moved in one is never what someone changed."""

    return frozenset(field.attname for field in model._meta.concrete_fields if not field.editable)


def derived_fields(object_type: str) -> frozenset[str]:
    """The derived fields of the models whose rows are stored as ``object_type``."""

    return frozenset[str]().union(
        *(_derived(model) for model, label in _AUDITED_MODELS.items() if label == object_type)
    )


@cache
def field_titles(object_type: str) -> dict[str, str]:
    """What the models whose rows are stored as ``object_type`` call each
    field they name in words of their own, as its form and page do."""

    return {
        field.name: capfirst(str(field.verbose_name))
        for model, label in _AUDITED_MODELS.items()
        if label == object_type
        for field in model._meta.fields
        if field.verbose_name != field.name.replace("_", " ")
    }


def private_fields(object_type: str) -> frozenset[str]:
    """The private fields of the models whose rows are stored as ``object_type``."""

    return frozenset(
        name for model, label in _AUDITED_MODELS.items() if label == object_type for name in private_in(model)
    )


def _capture(instance, names: tuple[str, ...]) -> dict:
    """What a later save is compared against, at the cost a read can afford.

    This runs for every instance a query returns, and almost none are saved.
    An immutable value is held as it is, and a JSON dict or list, which can
    change in place, as the bytes of its pickle: the cheapest whole copy, opened
    only by a save. Anything else (a file) is made readable now. Only loaded
    fields are read: a deferred one would fire a query per field per instance.
    """
    loaded = instance.__dict__
    held = {}
    for name in names:
        if name in loaded:
            value = loaded[name]
            kind = type(value)
            if kind in _IMMUTABLE:
                held[name] = value
            else:
                held[name] = pickle.dumps(value) if kind is dict or kind is list else _readable(value)
    return held


def _snapshot(instance, names: tuple[str, ...]) -> dict:
    """The instance's loaded concrete fields, as the log shows them."""
    loaded = instance.__dict__
    return {name: _readable(loaded[name]) for name in names if name in loaded}


def _shown(held: dict | None) -> dict | None:
    """A capture, as the log shows it."""
    if held is None:
        return None
    return {
        name: _readable(pickle.loads(value) if type(value) is bytes else value)  # noqa: S301 - ``_capture`` wrote it
        for name, value in held.items()
    }


def _changes(before: dict | None, after: dict, secret: frozenset) -> dict:
    """Which fields moved, and what they moved between: a pair for a plain
    value, and for a record or list the pair of each value in it that moved,
    in words, by where it is.

    `before` is None for an instance constructed rather than read: nothing
    is known about the previous state, so nothing is claimed about it.
    """
    if before is None:
        return {}
    changed: dict[str, list[Any] | dict[str, Any]] = {}
    for name, new in after.items():
        if name not in before or before[name] == new:
            continue
        if name in secret:
            changed[name] = [REDACTED, REDACTED]
        elif isinstance(before[name], (dict, list)) or isinstance(new, (dict, list)):
            if inner := _inner_changes(before[name], new):
                changed[name] = inner
        else:
            changed[name] = [before[name], new]
    return changed


# Who a row names when its request's caller never signed in.
ANONYMOUS = "anonymous"


class Unattributed(RuntimeError):
    """An audit row written with nothing bound to say who acted: a door that did not bind."""


def attributed(doing: str) -> OperationContext:
    context = bound()
    if context is None:
        raise Unattributed(
            f"{doing} with no operation bound. Every door binds one where it starts "
            "(hq.platform.core.attribution); work outside a door binds its own with audit_operation."
        )
    return context


@contextmanager
def audit_connection(connection_ref: str) -> Iterator[None]:
    """Name the connection the events in this block went through."""

    with _connection_context.set(str(connection_ref or "").strip()):
        yield


@contextmanager
def stamped(stamp: Stamp) -> Iterator[None]:
    """Let ``stamp`` date and attribute each event recorded in the block.

    For a seed, whose records are all written in one moment: the log is
    append-only, so an event is written with its time and author or not at
    all. ``stamp(obj, action, object_type)`` answers ``created_at``, ``user``,
    ``metadata`` to merge in or the ``operation_id`` of the request that made
    it, or None to leave the event as it is.
    """

    with _stamp_context.set(stamp):
        yield


def audited_labels() -> dict[type[Model], str]:
    """Each registered model and the label its audit rows are stored under."""

    return dict(_AUDITED_MODELS)


@cache
def _model_plurals() -> dict[str, str]:
    """The plural a model declares, by its class name and by its audit label.

    Only a declared one: Django's default is the singular with an "s", which
    is the guess ``labels.plural`` exists to replace.
    """

    declared = {
        model: capfirst(str(model._meta.verbose_name_plural))
        for model in reversed(apps.get_models())
        if "verbose_name_plural" in model._meta.original_attrs
    }
    return {
        **{model.__name__: many for model, many in declared.items()},
        **{_AUDITED_MODELS[model]: many for model, many in declared.items() if model in _AUDITED_MODELS},
    }


def object_type_plural(stored: str) -> str:
    """Many of an audit row's object type: "Calendar entries", "Managed resources".

    The model's own ``verbose_name_plural`` where it declares one, and
    otherwise the label as ``labels.plural`` spells many of it. The one place
    a type's plural comes from, so no page appends an "s" to a label.
    """

    if not stored:
        return ""
    return _model_plurals().get(stored) or plural(object_type_label(stored))


def audited_subjects() -> frozenset[type[Model]]:
    """The registered models whose rows name the record they are about (``subject``)."""

    return frozenset(_SUBJECTS)


@contextmanager
def withdrawn(*models: type[Model]) -> Iterator[dict[type[Model], str]]:
    """Take `models` out of audit for the block, yielding each one's label.

    For a test that audits a model its own way: inside the block the model has
    no audit receiver and may be registered again, and after it the registry
    and the model signals' receivers are as they were.
    """

    unknown = [model.__name__ for model in models if model not in _AUDITED_MODELS]
    if unknown:
        raise LookupError(f"Not audited: {', '.join(unknown)}.")
    registry = dict(_AUDITED_MODELS)
    subjects = dict(_SUBJECTS)
    connections = dict(_CONNECTIONS)
    receivers = {signal: list(signal.receivers) for signal in _SIGNALS}
    labels = {model: _AUDITED_MODELS.pop(model) for model in models}
    for model in models:
        _SUBJECTS.pop(model, None)
        _CONNECTIONS.pop(model, None)
    for signal in _SIGNALS:
        for model in models:
            signal.disconnect(sender=model, dispatch_uid=AUDIT_DISPATCH_UID)
    try:
        yield labels
    finally:
        _AUDITED_MODELS.clear()
        _AUDITED_MODELS.update(registry)
        _SUBJECTS.clear()
        _SUBJECTS.update(subjects)
        _CONNECTIONS.clear()
        _CONNECTIONS.update(connections)
        for signal, kept in receivers.items():
            with signal.lock:
                signal.receivers = kept
                signal.sender_receivers_cache.clear()


def say_on_save(instance: Model, said: str) -> None:
    """What a registered row's next save means, the sentence its event carries in place of what it moved."""

    instance.__dict__["audit_said"] = said


def say_on_delete(instance: Model, said: str) -> None:
    """What a registered row's deletion means, the sentence its event carries in place of "Deleted"."""

    instance.__dict__["audit_gone"] = said


def register_audit(
    model: type[Model],
    type_label: str,
    *,
    redact: Iterable[str] = (),
    observation: Iterable[str] = (),
    connection: Callable[[Any], str] | None = None,
    redact_for: Callable[[Any], Iterable[str]] | None = None,
    subject: Callable[[Any], Reference] | None = None,
    named: Callable[[Any], str] | None = None,
    own: Callable[[Any], bool] | None = None,
    unrecorded: Callable[[Any], bool] | None = None,
    required: bool = False,
) -> None:
    """Register a model so create/update/delete events land in the audit log.

    A field declared ``editable=False`` is HQ's own and no change (``_derived``).
    `redact` names fields whose values never reach the log, `redact_for` more
    for one instance. `connection` gives an instance's connection_ref,
    `observation` the fields that only record HQ looking, `subject` the thing
    a row is about (the instance itself where its model declares
    ``referable``), `named` what a person calls an instance whose own name is
    a key they do not know it by, `own` whether HQ made an instance of its own
    accord, which is no event: what came of it is. `unrecorded` whether
    nothing done to an instance is an event, its change and its end included.
    `required` fails the save
    with its row, for a change that must not commit unrecorded.
    """

    if model in _AUDITED_MODELS:
        return
    _AUDITED_MODELS[model] = type_label
    if subject is None and "referable" in vars(model):
        subject = lambda row: reference_to(row)  # noqa: E731, PLW0108 - read when a row is written, once every app is loaded
    if subject is not None:
        _SUBJECTS[model] = subject
    if named is not None:
        _NAMES[model] = named
    if connection is not None:
        _CONNECTIONS[model] = connection
    secret = frozenset(redact)
    # Fields that record HQ *looking*, not the world changing. A sweep confirms
    # hundreds of declarations per pass and stamps the time on each; audited as
    # changes that is a row per resource per sweep saying "checked, still fine",
    # burying every real event. The stamp is still written and still read by the
    # staleness rules; it is just not an event on its own.
    looked = frozenset(observation)

    names = _tracked(model)
    derived = _derived(model)

    @receiver(post_init, sender=model, weak=False, dispatch_uid=AUDIT_DISPATCH_UID)
    def _on_init(instance, **kwargs):
        # What the row looked like when it was read. Taken here rather than
        # re-read on save, which would put a second query on every write.
        instance._audit_snapshot = _capture(instance, names)

    @receiver(post_save, sender=model, weak=False, dispatch_uid=AUDIT_DISPATCH_UID)
    def _on_save(instance, created, **kwargs):
        mine = own if created else None
        if any(asked is not None and asked(instance) for asked in (mine, unrecorded)):
            instance._audit_snapshot = _capture(instance, names)
            return
        changes = {}
        if not created:
            changes = _changes(
                # One read before its model was registered carries no capture, and claims no change.
                _shown(getattr(instance, "_audit_snapshot", None)),
                _snapshot(instance, names),
                secret | frozenset(redact_for(instance) if redact_for else ()),
            )
            # A save that changed nothing is not an event. Django writes
            # every field on every `save()`, so an unchanged re-submit would
            # otherwise leave a row saying "Updated" and meaning nothing.
            if not changes:
                return
            # Nor is a save that only recorded having looked. Dropped after the
            # diff rather than before it, so the timestamp still appears beside
            # a real change and only disappears when it is the whole story.
            # Nor one that moved only HQ's own fields, unless the one saving it
            # said what it means: a renewed certificate moves nothing else.
            moved = changes.keys() - looked
            changes = {name: change for name, change in changes.items() if name not in derived}
            if not moved or (moved <= derived and not instance.__dict__.get("audit_said")):
                instance._audit_snapshot = _capture(instance, names)
                return
        _record(
            AuditLog.Action.CREATED if created else AuditLog.Action.UPDATED,
            type_label,
            # What this save meant, when the one saving it knows, once; else
            # what it moved.
            str(instance.__dict__.pop("audit_said", "") or "") or changes_said(type_label, changes),
            obj=instance,
            metadata={"changes": changes} if changes else None,
            connection=_connection_of(connection, instance),
            required=required,
        )
        # Re-armed for the next save in the same request: without this, a
        # second save would re-report the first one's changes.
        instance._audit_snapshot = _capture(instance, names)

    @receiver(post_delete, sender=model, weak=False, dispatch_uid=AUDIT_DISPATCH_UID)
    def _on_delete(instance, **kwargs):
        # What going away meant, when the one removing it knows: a read request
        # answered, a declaration forgotten. "Deleted" otherwise.
        if unrecorded is not None and unrecorded(instance):
            return
        _record(
            AuditLog.Action.DELETED,
            type_label,
            str(instance.__dict__.get("audit_gone", "") or ""),
            obj=instance,
            connection=_connection_of(connection, instance),
            required=required,
        )


def _connection_of(extract: Callable[[Any], str] | None, instance) -> str:
    if extract is None:
        return ""
    try:
        return str(extract(instance) or "")
    except Exception:  # attribution never blocks the event
        logger.exception("Could not name the connection of an audited %s", type(instance))
        return ""


def subject_of(obj: Model | None) -> str | None:
    """What a row about ``obj`` is about, as its model registered it
    (``register_audit``'s ``subject``) and ``subject_reference`` reads it back, or None."""

    if obj is None:
        return None
    subject = _SUBJECTS.get(type(obj))
    if subject is None:
        return None
    try:
        about = subject(obj)
    except Exception:  # attribution never blocks the event
        logger.exception("Could not name the subject of an audited %s", type(obj))
        return None
    # A declaration is stored by its key alone, so its own rows and every row
    # about it share one ``?about=`` story.
    return (about.identity if about.kind == Kind.RESOURCE else str(about)) if about.identity else None


def name_of(obj: Model) -> str:
    """What a person calls ``obj``: its model's registered ``named`` (a record
    stored by its key named by what it stands for), else its own ``str``."""

    named = _NAMES.get(type(obj))
    try:
        if named is not None and (name := named(obj)):
            return name
    except Exception:  # attribution never blocks the event
        logger.exception("Could not name an audited %s", type(obj))
    try:
        return str(obj)
    except Exception:  # noqa: BLE001 - an object's own __str__ may raise
        return ""


def audit_events() -> QuerySet[AuditLog]:
    """Queryable audit history without exposing the host model as plugin API."""

    return AuditLog.objects.all()


class _About(TypedDict, total=False):
    """What a row says beside its act, its type and its words."""

    obj: Model | None
    metadata: dict | None
    facets: Iterable[Facet]
    user: AbstractBaseUser | None
    connection: str
    # What a person calls the object, where its own name is a key and its model registered no ``named``.
    name: str


# An act that changes no row HQ keeps.
Act = Literal[
    AuditLog.Action.LOGIN,
    AuditLog.Action.LOGOUT,
    AuditLog.Action.LOGIN_FAILED,
    AuditLog.Action.UPLOADED,
    AuditLog.Action.EXPORTED,
    AuditLog.Action.IMPORTED,
    AuditLog.Action.SETTINGS_CHANGED,
    AuditLog.Action.VIEWED,
    AuditLog.Action.DENIED,
    AuditLog.Action.OBSERVED,
]


# A required event raises rather than return nothing, so its caller is told it
# has a row; any other may be skipped by a failed write.
@overload
def record_event(
    *, action: Act, type_label: str = "", message: str = "", required: Literal[True], **about: Unpack[_About]
) -> AuditLog:
    pass


@overload
def record_event(
    *, action: Act, type_label: str = "", message: str = "", required: bool = False, **about: Unpack[_About]
) -> AuditLog | None:
    pass


def record_event(
    *, action: Act, type_label: str = "", message: str = "", required: bool = False, **about: Unpack[_About]
) -> AuditLog | None:
    """Record an act no other row says. A change to a row is written by its
    model's signal (``register_audit``), one act over many rows by
    ``record_operation`` and the end of work by ``work_ended``."""

    return _record(action, type_label, message, required=required, **about)


@stored_values()
def _record(
    action: AuditLog.Action,
    type_label: str,
    message: str,
    *,
    obj: Model | None = None,
    metadata: dict | None = None,
    facets: Iterable[Facet] = (),
    user: AbstractBaseUser | None = None,
    required: bool = False,
    connection: str = "",
    name: str = "",
) -> AuditLog | None:
    """Write an audit row: a change's own (in a transaction that changed a
    row, or ``required``) commits with it or neither does, and any other is
    best effort, in a savepoint of its own."""

    # A page fetched on a guess does nothing worth recording, so it does not
    # get as far as recording it.
    speculation.refuse("it does something the audit log records")
    # Raised before the best-effort write below, so a path that reaches here
    # unbound fails where it runs rather than leaving a row nobody wrote.
    context = attributed(f"A {action} row was recorded")
    user = user or _signed_in(context)
    if user is not None and not user.is_authenticated:
        user = None

    object_type = type_label or (obj.__class__.__name__ if obj is not None else "")
    object_id = str(obj.pk) if obj is not None else ""
    # What a person called it then, kept with the row as its one record, so no
    # reader names it again from records that have moved since.
    object_repr = (name or (name_of(obj) if obj is not None else ""))[:200]

    stamp = _stamp_context.get()
    stamps = (stamp(obj, action, object_type) if stamp is not None else None) or {}
    user = stamps.get("user", user)
    subject = subject_of(obj)
    operation_id = stamps.get("operation_id", context.operation_id)
    # A row a seed dates under an operation of its own is that operation's root.
    trace = context.chain if "operation_id" not in stamps else tracing.chain_id(operation_id)
    # Facets first, so an explicit `metadata` key still wins.
    event_metadata = {
        "interface": context.interface,
        "actor": _actor(context, user, stamped_user="user" in stamps),
        "operation": context.operation,
        # A root's chain is its own id, which the column reads where none is written.
        **({"trace": trace} if trace and trace != operation_id else {}),
        **({"device": context.device} if context.device else {}),
        **({"subject": subject} if subject else {}),
        **({"cause": context.cause} if context.cause else {}),
        **({"approved_by": context.approved_by} if context.approved_by else {}),
        **({"approval": context.approval} if context.approval else {}),
        **({"passkey_used": context.passkey_at} if context.passkey_at else {}),
        **facet_metadata(facets),
        **(metadata or {}),
        **stamps.get("metadata", {}),
    }

    write = partial(
        AuditLog.objects.create,
        user=user,
        action=action,
        object_type=object_type,
        object_id=object_id,
        object_repr=object_repr,
        operation_id=operation_id,
        connection=(str(connection or "").strip() or _connection_context.get())[:160],
        message=message,
        metadata=event_metadata,
        **({"created_at": stamps["created_at"]} if "created_at" in stamps else {}),
    )
    own = required or database.changed()
    row = write() if own else best_effort(write)
    if row is None:
        return None
    if own and (writer := derivations.writer()) is not None:
        # The reader who made a change is never served an answer from before it.
        transaction.on_commit(partial(derivations.wrote, writer), robust=True)
    for rows in _tallies.get():
        rows.append(row)
    emit_line("audit.recorded", _line(row))
    return row


def best_effort[T](write: Callable[[], T]) -> T | None:
    """An audit write that never undoes the work around it: in a savepoint of
    its own, its failure logged. A stale transaction, which runs again
    (``database.serialized``), and an unbound door still raise."""

    try:
        with transaction.atomic() if transaction.get_connection().in_atomic_block else nullcontext():
            return write()
    except Stale, Unattributed:
        raise
    except Exception:
        logger.exception("Failed to write AuditLog entry")
        return None


@contextmanager
def tallied() -> Iterator[list[AuditLog]]:
    """The rows recorded in the block, a nested block's included: what the job
    runner and the capability runner count of the work they run."""

    rows: list[AuditLog] = []
    with _tallies.set((*_tallies.get(), rows)):
        yield rows


def made_in(record: Model) -> tuple[str, str]:
    """The operation whose row made ``record``, where that is not its own, and
    the chain that row is part of: a held request made under its own id is
    still in the chain of the ask that made it. "" for each for a record no
    row made."""

    label = _AUDITED_MODELS.get(type(record))
    if label is None:
        return "", ""
    made = (
        AuditLog.objects.filter(object_type=label, object_id=str(record.pk), action=AuditLog.Action.CREATED)
        .order_by("created_at", "pk")
        .values_list("operation_id", "trace")
        .first()
    )
    if made is None:
        return "", ""
    operation, chain = made
    return ("" if operation == str(record.pk) else operation), chain


def last_set(record: Model, name: str) -> AuditLog | None:
    """The event that last set the field ``name`` of ``record``: the change that
    moved it, else the one that made the record; None where no row says."""

    told = AuditLog.objects.filter(object_type=_AUDITED_MODELS[type(record)], object_id=str(record.pk))
    sets = Q(action=AuditLog.Action.CREATED) | Q(**{f"metadata__changes__{name}__isnull": False})
    return told.filter(sets).order_by("-created_at", "-pk").first()


@dataclass(frozen=True, slots=True)
class Outcome:
    """How a piece of work ended: ``seconds`` how long it took where that was
    measured, ``problem`` whether it finished and left something wrong,
    ``facets`` what it measured of itself, ``routine`` an end of work
    only HQ asked for that changed nothing, and ``filed_under`` its row's type where no audit registration names one."""

    message: str
    seconds: float | None = None
    ok: bool = True
    problem: bool = False
    routine: bool = False
    facets: tuple[Facet, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)
    filed_under: str = ""


def work_ended(row: Model | None, outcome: Outcome) -> AuditLog | None:
    """The one row saying how the work ``row`` stands for ended, a job's or a
    controller's operation's, beside the rows its work wrote; None for work
    HQ keeps no record of, which ``filed_under`` names.
    Required: an end that cannot be recorded does not commit."""

    model: Any = type(row)
    return _record(
        AuditLog.Action.FAILED
        if not outcome.ok
        else AuditLog.Action.PROBLEM_FOUND
        if outcome.problem
        else AuditLog.Action.OBSERVED
        if outcome.routine
        else AuditLog.Action.DONE,
        _AUDITED_MODELS.get(model) or outcome.filed_under,
        outcome.message,
        obj=row,
        # How long it took as a number, comparable with the last run's.
        facets=(
            *(() if outcome.seconds is None else (Timing(duration_ms=round(outcome.seconds * 1000)),)),
            *outcome.facets,
        ),
        metadata=outcome.detail,
        connection=_connection_of(_CONNECTIONS.get(model), row),
        required=True,
    )


def _signed_in(context: OperationContext) -> Any:
    # The request is what a context variable holds, never its lazy user:
    # asgiref compares a variable's values when it restores a context
    # (``asgiref.sync._restore_context``), and comparing the lazy user would
    # load it from the session on the event loop's thread.
    return signed_in(request_context.current()) or (context.person() if context.person else None)


def bound_who() -> Attribution:
    """Who a row written now names (``who``), before one is: a sentence a
    row carries (``say_on_save``) names its actor as the row does."""

    context = attributed("Who acts was asked")
    user = _signed_in(context)
    user = user if user is not None and user.is_authenticated else None
    metadata = {"interface": context.interface, "actor": _actor(context, user, stamped_user=False)}
    return replace(who(AuditLog(user=user, metadata=metadata)), stored=True)


def _actor(context: OperationContext, user: AbstractBaseUser | None, *, stamped_user: bool) -> str:
    """Who a row says acted, in its own text, which outlives the account the
    user column points at: a seed's stamped author, else the operation's actor,
    else whoever the request had signed in when the row was written."""

    if stamped_user and user is not None:
        return user.get_username()
    if context.actor:
        return context.actor
    return user.get_username() if user is not None else ANONYMOUS


def _line(row: AuditLog) -> dict[str, Any]:
    """A stored row as its log line carries it: what was written, redacted as it was."""

    metadata = row.metadata or {}
    return {
        "id": row.pk,
        "created_at": row.created_at.isoformat(),
        "action": row.action,
        "user_id": row.user_id,
        "actor": metadata.get("actor"),
        "interface": metadata.get("interface"),
        "device": metadata.get("device"),
        "object_type": row.object_type,
        "object_id": row.object_id,
        "object_repr": row.object_repr,
        "operation_id": row.operation_id,
        "connection": row.connection,
        "message": row.message,
        "metadata": metadata,
    }


def emit_line(event: str, line: dict[str, Any]) -> None:
    """Write ``line`` as one JSON line on the audit logger once the write it
    describes commits, and never for one rolled back.

    The copy of the log outside HQ: what a reader of the container's output,
    or a shipper of it, holds even if the database is lost or rewritten.
    """

    transaction.on_commit(
        lambda: logger.info("%s %s", event, line["id"], extra={"event": event, "audit": line}),
        robust=True,
    )


def record_operation(
    operation: str,
    message: str,
    *,
    action: Literal[
        AuditLog.Action.CREATED, AuditLog.Action.UPDATED, AuditLog.Action.DELETED
    ] = AuditLog.Action.UPDATED,
    required: bool = False,
    **about: Unpack[_About],
) -> AuditLog | None:
    """Record one act that changed many rows, or a row no signal writes, which its own rows do not say.

    ``facets`` is the typed form of what it moved and the one to prefer, so
    "how much changed" is comparable with every other; ``metadata`` is for
    what no facet covers, and wins on a key collision.
    """

    return _record(action, operation, message, required=required, **about)


def last_activity(connections: Iterable[str]) -> dict[str, AuditLog]:
    """The latest audit event per named connection, in one query however many."""

    refs = {ref for ref in connections if ref}
    if not refs:
        return {}
    # The end of each one's own stretch of the index, whose words the blanks are left out in (``named_in``).
    latest = RawSQL(
        "SELECT (SELECT id FROM core_auditlog WHERE connection = named.value AND NOT (connection = '')"
        " ORDER BY created_at DESC, id DESC LIMIT 1) FROM json_each(%s) AS named",
        (json.dumps(sorted(refs)),),
    )
    return {
        event.connection: event
        for event in AuditLog.objects.filter(pk__in=latest).only(
            "pk", "action", "object_type", "object_repr", "message", "metadata", "connection", "created_at"
        )
    }


def prune_routine(*, days: int) -> int:
    """Delete routine machine events older than ``days``; return how many.

    Only ROUTINE_EVENTS with no user are eligible.
    """

    if days < 1:
        raise ValueError("Routine audit retention must be at least one day.")
    kinds = Q(pk__in=[])
    for action, object_type in ROUTINE_EVENTS:
        kinds |= Q(action=action, object_type=object_type)
    eligible = AuditLog.objects.filter(
        kinds,
        user__isnull=True,
        created_at__lt=timezone.now() - timedelta(days=days),
    )
    return database.delete_by_rows(eligible).total()
