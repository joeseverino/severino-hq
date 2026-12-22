"""The changes to a domain its findings name, each derived from what HQ read of
the domain's account, never from the caller's input.

Each targets the domain's declaration, a kind the public sees, so an agent's
call waits for a person (``default_hold``), and each writes through the
ordinary declaration write and the controller's own action under the one
Cloudflare token, so asking again changes nothing. TLS settings are held by a
declaration of their own, beside the domain's.

- Raising TLS sets the domain's encryption mode and minimum TLS version to the
  stronger of its own and the strongest other domain's, as last read: it can
  only raise either, and only to a value another domain of the account holds.
- Clearing challenges deletes the ``_acme-challenge`` TXT records the domain's
  last read holds, each by its name and value, and refuses while an issuance
  is under way, whose records those may be. No other record is ever named.
"""

from typing import Annotated, Literal, TypedDict

from django.db import transaction

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_adapters.cloudflare import DNS_RECORD_KIND, ZONE_KIND, ZONE_TLS_KIND

from .answer_fields import CallMessage
from .approval_subjects import COMPARED, WARNINGS, ApprovalSubject, measured_by
from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError
from .records.saves import held
from .resource_operations import OperationAsked, OperationCommand, ResourceSaved
from .security import Capability
from .ui import counted, ended
lazy from .approvals import baseline_of
lazy from .capabilities import Consented
lazy from .infrastructure import MANAGED_RECORD, ManagedResourceCommand, save_managed_resource, suggest_key
lazy from .resource_operations import declare_applied, request_removal
lazy from .zone_insights import SSL_MODES, stronger_postures, tls_mode, zone_postures
lazy from .zones import find_zone

RAISE_TLS = "infrastructure.zone.tls.update"
CLEAR_CHALLENGES = "infrastructure.zone.challenges.delete"
# The names a certificate order answers DNS-01 at (RFC 8555, section 8.4).
CHALLENGE = "_acme-challenge."
STRICT_TAKES_DOWN = "Strict encryption takes any site on {zone} down whose origin lacks a valid certificate."


def _zone(current_key: str, expected_updated_at: str | None) -> ManagedResource:
    return held(ManagedResource, MANAGED_RECORD, {"key": current_key, "kind": ZONE_KIND}, expected_updated_at)


def _version(found: dict) -> tuple[int, ...]:
    return tuple(int(part) for part in str(found.get("min_tls_version", "") or "0").split(".") if part.isdigit())


def _raised(zone: ManagedResource) -> tuple[dict, dict]:
    """The TLS settings ``zone`` is raised to, and those it holds now."""

    name = normalized_hostname(zone.spec.get("zone"))
    postures = zone_postures()
    stronger = stronger_postures(name, postures)
    if not stronger:
        raise PolicyError("No other domain HQ reads uses stronger TLS settings than this one.")
    _rank, _best, target = max(stronger, key=lambda each: each[0])
    mine = postures[name]
    mode = max(tls_mode(mine), tls_mode(target), key=SSL_MODES.index)
    minimum = max(mine, target, key=_version).get("min_tls_version")
    if not minimum:
        raise PolicyError("HQ has not read the minimum TLS version of either domain.")
    holds = {"zone": name, "ssl": tls_mode(mine), "min_tls_version": mine.get("min_tls_version", "")}
    return {"zone": name, "ssl": mode, "min_tls_version": minimum}, holds


def _tls_measured(_command: OperationCommand, target: object = None) -> ApprovalSubject | None:
    """What a held raise is measured against: the domain's declaration and the
    settings it raises, with the warning a raise to strict carries, since
    strict refuses an origin without a valid certificate and so takes its site
    down."""

    zone = ManagedResource.objects.filter(key=str(target)).first()
    if zone is None:
        return None
    try:
        if zone.kind != ZONE_KIND:
            raise PolicyError("Only a domain's TLS settings are raised.")
        spec, holds = _raised(zone)
    except PolicyError:
        return ApprovalSubject(zone.kind, zone.key, {**baseline_of(zone), WARNINGS: []})
    raises_to_strict = spec["ssl"] == "strict" and holds["ssl"] != "strict"
    warnings = [STRICT_TAKES_DOWN.format(zone=spec["zone"])] if raises_to_strict else []
    raised = {"before": holds, "after": spec, "kind": ZONE_TLS_KIND}
    return ApprovalSubject(zone.kind, zone.key, {**baseline_of(zone), COMPARED: raised, WARNINGS: warnings})


@measured_by(_tls_measured)
@transaction.atomic
def raise_tls(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
    expected_updated_at: str | None = None,
) -> ResourceSaved | OperationAsked:
    """Hold the domain to the stronger of its own TLS settings and the strongest
    other domain's, and apply them."""

    spec, _holds = _raised(_zone(current_key, expected_updated_at))
    return declare_applied(ZONE_TLS_KIND, spec, command, consented=consented)


class ChallengesCleared(TypedDict):
    """The left-over challenge records whose deletion was asked for."""

    ok: Literal[True]
    records: Annotated[list[str], Describe("The keys of the challenge records asked to be deleted.")]
    message: CallMessage


@transaction.atomic
def clear_challenges(
    command: OperationCommand,
    *,
    consented: Consented,
    current_key: str,
    expected_updated_at: str | None = None,
) -> ChallengesCleared:
    """Delete the domain's left-over ACME challenge records, each as last read."""

    zone = _zone(current_key, expected_updated_at)
    found = find_zone(normalized_hostname(zone.spec.get("zone")))
    stale = tuple(
        record
        for record in (found.records if found else ())
        if record.record_type == "TXT" and record.name.startswith(CHALLENGE)
    )
    if not stale:
        raise PolicyError("The domain holds no left-over challenge record.")
    if any(record.observed_only for record in stale):
        raise PolicyError("HQ reads this domain through a connection that only observes, so it deletes nothing there.")
    if OperationRequest.objects.filter(action=OperationRequest.Action.RENEW, state__in=UNENDED).exists():
        raise PolicyError("A certificate is being issued, and these may be its challenges. Ask again once it ends.")
    keys = []
    for record in stale:
        spec = {
            "zone": found.zone,
            "name": record.name,
            "record_type": "TXT",
            "content": record.content,
            "ttl": int(record.ttl or 1),
            "proxied": False,
        }
        key = record.resource_key or suggest_key(DNS_RECORD_KIND, spec)
        if not record.resource_key:
            # Switched off, so nothing applies it while its deletion waits.
            save_managed_resource(
                ManagedResourceCommand(key=key, kind=DNS_RECORD_KIND, spec=spec, enabled=False), consented=consented
            )
        request_removal(command, consented=consented, current_key=key)
        keys.append(key)
    return {
        "ok": True,
        "records": keys,
        "message": ended(
            f"Deleting {counted(len(keys), 'left-over challenge record', 'left-over challenge records')} from {found.zone}"
        ),
    }


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            RAISE_TLS,
            "Raise a domain's encryption mode and minimum TLS version to the strongest another domain uses.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            raise_tls,
            "key",
            "infrastructure",
            target_label="Domain",
            target_help="The domain whose TLS settings to raise.",
            target_query=(("kind", ZONE_KIND),),
            execution_notes=(
                "Read every domain's TLS settings as last read, and refuse when none is stronger than this one.",
                "Hold the domain to the stronger of its own and the strongest one's mode and minimum version, never lower.",
                "Apply them at Cloudflare as a floor, raising only a setting held weaker there.",
                "A raise to strict takes down a site whose origin lacks a valid certificate.",
            ),
            label="Raise a domain's TLS settings",
            verb="Raise TLS settings",
            wants="raise the TLS settings of {target}",
        ),
        CapabilitySpec(
            CLEAR_CHALLENGES,
            "Delete the ACME challenge records a domain still holds after the issuance that made them.",
            # A change, never a destructive one: it deletes only records that
            # serve nothing once their issuance ended, so its finding may offer
            # it as a press, and an agent's call waits as the domain's kind holds.
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            clear_challenges,
            "key",
            "infrastructure",
            target_label="Domain",
            target_help="The domain whose left-over challenge records to delete.",
            target_query=(("kind", ZONE_KIND),),
            execution_notes=(
                "Read the domain's _acme-challenge TXT records as last read, and refuse when it holds none.",
                "Refuse while a certificate is being issued, whose challenges they may be.",
                "Delete each at Cloudflare by its name and value, and no other record.",
            ),
            label="Delete left-over challenge records",
            verb="Delete challenge records",
            wants="delete the left-over challenge records of {target}",
        ),
    )
