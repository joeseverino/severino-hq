"""What a plain record domain gets from its ``Records`` declaration.

Its commands, deletion, write and delete permissions, web write and health count
are read off ``application.domains``, so a record domain is declared there once
and never listed here. Every door, the web's forms included
(``writes.RecordFormMixin``), sends a command to the domain's ``save`` service
through its capability, which ends in the model's own ``full_clean``.
"""

from collections.abc import Callable
from functools import partial
from typing import Any

from ..command_target import Target, stored
from ..contracts import Effect
from ..deletion import DeleteCommand, RecordDeleted, delete_record
from ..domains import host_records, records_of
from ..host_sections import load
from ..integration_specs import CapabilitySpec, Kept
from ..labels import adding, one
from ..security import Principal
from .declaration import Records
from .saves import as_sent

# What an update's input schema says of a field its caller leaves out (``records.saves.written``).
KEPT = "A field left out keeps its value."
# What opens every record's form, and so what its update is called: "Edit an asset".
EDIT = "Edit"
# What opens its deletion's confirmation, and what confirms it.
DELETE = "Delete"


def acts_on(records: Records) -> Target[Any]:
    """One record of a domain, as every command on it names it."""

    return Target(
        noun=records.title or records.noun,
        find=stored(load(records.model), records.lookup),
        sent_as=records.target,
        resource=records.resource,
    )


def deleter(resource: str) -> Callable[..., RecordDeleted]:
    """The confirmed delete for one record domain, in the host call contract."""

    records = records_of(resource)

    def delete(
        command: DeleteCommand,
        *,
        principal: Principal,
        expected_updated_at: str | None = None,
        current: Any,
    ) -> RecordDeleted:
        return delete_record(
            current,
            target=str(getattr(current, records.lookup)),
            command=command,
            type_name=records.noun,
            called=records.called,
            expected_updated_at=expected_updated_at,
            after_commit=load(records.on_delete) if records.on_delete else None,
        )

    delete.__name__ = f"delete_{resource}"
    return delete


def records_for(model: type) -> Records:
    """The record declaration whose model is ``model``."""

    for records in host_records():
        if load(records.model) is model:
            return records
    raise LookupError(f"No host domain declares records for {model.__name__}.")


def as_an_update_declares(schema: dict[str, Any], always_sent: frozenset[str] = frozenset()) -> dict[str, Any]:
    """A command's schema as an update on a record that exists takes it: a
    field left out keeps what the record holds, so none has a default and only
    one the record cannot give back (``always_sent``) is required."""

    properties = {
        name: {key: value for key, value in declared.items() if key != "default"}
        for name, declared in schema.get("properties", {}).items()
    }
    updated = {**schema, "properties": properties, "description": KEPT}
    required = [name for name in schema.get("required", ()) if name in always_sent]
    if required:
        updated["required"] = required
    else:
        updated.pop("required", None)
    return updated


def _specs(records: Records) -> tuple[CapabilitySpec, ...]:
    title = records.title or records.noun
    command = load(records.command)
    # verb, declared, effect, permission, command, handler, label, targeted
    verbs = (
        ("create", records.create, Effect.REMOTE_WRITE, records.write, command, records.save, adding(title), False),
        ("update", True, Effect.REMOTE_WRITE, records.write, command, records.save, f"{EDIT} {one(title)}", True),
        (
            "delete",
            True,
            Effect.DESTRUCTIVE,
            records.delete,
            DeleteCommand,
            deleter(records.resource),
            f"Delete {one(title)}",
            True,
        ),
    )
    wording = {verb: (summary, label) for verb, summary, label in records.wording}
    target = acts_on(records)
    return tuple(
        CapabilitySpec(
            f"{records.noun}.{verb}",
            # Its label says what it does; a domain's own wording says more.
            wording.get(verb, ("", ""))[0],
            effect,
            permission,
            command_type,
            load(handler) if isinstance(handler, str) else handler,
            target if targeted else None,
            records.resource,
            Kept(partial(as_sent, command=command)) if verb == "update" else None,
            label=wording.get(verb, ("", ""))[1] or label,
            verb={"update": EDIT, "delete": DELETE}.get(verb, ""),
            variants=tuple((variant, words) for of, variant, words in records.variants if of == verb),
        )
        for verb, declared, effect, permission, command_type, handler, label, targeted in verbs
        if declared
    )


def capability_specs() -> tuple[CapabilitySpec, ...]:
    return tuple(spec for records in host_records() for spec in _specs(records))


def counts() -> dict[str, int]:
    """How many records each domain holds, counting only what any reader may see."""

    return {
        records.resource: (load(records.visible)() if records.visible else load(records.model).objects.all()).count()
        for records in host_records()
    }
