"""What a resource is supposed to be, including whatever it resolves to.

A certificate names where it installs, and how each place takes a certificate
is stated on the place, so the fingerprint covers the resolved form and a
resource can fall out of date without anyone editing it. Why a save is then
not local: docs/Architecture.md#infrastructure-control-plane.
"""

from typing import Any

from django.db import transaction

from hq.platform.application.projection import shared_until_written
from hq.platform.core.digests import digest
lazy from hq.platform.application.infrastructure import delivery_targets
lazy from hq.platform.application.locate import names_at

from .models import ManagedResource
from .provider_spec import ProviderResolutionContext
from .providers import PROVIDERS, resolve_provider_spec, validate_spec


def _fingerprint(record: ManagedResource) -> str:
    """The digest of everything ``record`` asks for, resolved references included.

    An unresolvable reference fingerprints the authored spec instead of raising:
    a certificate naming a target that does not exist yet is a thing to show on
    the resource, not a reason to refuse the save that would fix it.
    """

    desired: dict[str, Any] = {"kind": record.kind, "spec": record.spec, "enabled": record.enabled}
    try:
        resolved = resolve_provider_spec(
            record.kind,
            record.spec,
            context=ProviderResolutionContext(
                delivery_targets=delivery_targets() if PROVIDERS[record.kind].resolver else (),
                resource_key=record.key,
                names_at=names_at,
            ),
        )
    except KeyError, TypeError, ValueError:
        resolved = record.spec
    if resolved != record.spec:
        desired["resolved"] = resolved
    # Stored fingerprints were taken over UTF-8 text, so text past ASCII is
    # kept as itself, or a resource declared with such text would read as changed.
    return digest(desired, ensure_ascii=False)


def _authored(record: ManagedResource) -> tuple[Any, ...]:
    return record.key, record.kind, record.spec, record.enabled, record.callbacks


def write_desired(
    record: ManagedResource,
    spec: dict[str, Any] | None = None,
    *,
    key: str | None = None,
    kind: str | None = None,
    enabled: bool | None = None,
    callbacks: dict[str, list[str]] | None = None,
) -> bool:
    """Save ``record``, new or as locked, holding what is given, and say
    whether that is new work.

    The generation moves when what it asks for moved: a field, or what the
    spec resolves to. A record never
    fingerprinted takes its first without moving, since HQ is adopting it, or
    every existing one would queue a reconcile. What moved only through
    something else it names is HQ's to note, not a change to the record.
    """

    was, fingerprinted = _authored(record), record.desired_fingerprint
    record.key = record.key if key is None else key
    record.kind = record.kind if kind is None else kind
    record.enabled = record.enabled if enabled is None else enabled
    record.callbacks = record.callbacks if callbacks is None else callbacks
    if spec is not None:
        record.spec = validate_spec(record.kind, spec)
    record.desired_fingerprint = _fingerprint(record)
    created = record._state.adding
    changed = created or _authored(record) != was
    moved = changed or fingerprinted not in ("", record.desired_fingerprint)
    if moved and not created:
        record.generation += 1
    record.full_clean()
    record.save(update_fields=None if changed else ("desired_fingerprint", "generation"))
    return moved


@transaction.atomic
def advance_dependents() -> list[str]:
    """Queue work for anything whose resolution moved, and say what moved."""

    with shared_until_written():
        return [
            record.key
            for record in ManagedResource.objects.select_for_update().filter(enabled=True)
            if _fingerprint(record) != record.desired_fingerprint and write_desired(record)
        ]
