"""The changes to a domain its findings name, each derived from what HQ read of
the domain's account, never from the caller's input.

Each names the domain and writes a kind of its own (``approval_subjects.Declares``),
which decides who waits for a person (``default_hold``), and each writes
through the ordinary declaration write and the controller's own action under
the one Cloudflare token, so asking again changes nothing. TLS settings are
held by a declaration of their own, beside the domain's.

- Raising TLS sets the domain's encryption mode and minimum TLS version to the
  stronger of its own and the strongest other domain's, as last read: it can
  only raise either, and only to a value another domain of the account holds.
- Clearing challenges deletes the ``_acme-challenge`` TXT records the domain's
  last read holds, each by its name and value, and refuses while an issuance
  is under way, whose records those may be. No other record is ever named.
"""

from typing import Annotated, Any, Literal, TypedDict

from django.db import transaction

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_adapters.cloudflare import DNS_RECORD_KIND, ZONE_KIND, ZONE_TLS_KIND

from .answer_fields import CallMessage
from .approval_subjects import Change, Declaration, Declares
from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError
from .resource_operations import OperationCommand, declare
from .security import Capability
from .ui import counted, ended
lazy from .capabilities import Consented
lazy from .infrastructure import ManagedResourceCommand, managed, save_managed_resource, suggest_key
lazy from .resource_operations import request_removal
lazy from .zone_insights import SSL_MODES, stronger_postures, tls_mode, zone_postures
lazy from .zones import find_zone

RAISE_TLS = "infrastructure.zone.tls.update"
CLEAR_CHALLENGES = "infrastructure.zone.challenges.delete"
STRICT_TAKES_DOWN = "Strict encryption takes any site on {zone} down whose origin lacks a valid certificate."


def _version(found: dict) -> tuple[int, ...]:
    return tuple(int(part) for part in str(found.get("min_tls_version", "") or "0").split(".") if part.isdigit())


def _raised(zone: ManagedResource) -> Change:
    """The domain's TLS settings raised to the stronger of its own and the
    strongest other domain's. A raise to strict takes down a site whose origin
    has no valid certificate, so its request warns of it."""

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
    spec = {"zone": name, "ssl": mode, "min_tls_version": minimum}
    return Change(
        kind=zone.kind,
        key=zone.key,
        before=holds,
        after=spec,
        worded_by=ZONE_TLS_KIND,
        warnings=(STRICT_TAKES_DOWN.format(zone=name),) if mode == "strict" != holds["ssl"] else (),
        declares=(Declaration(spec=spec),),
    )


class ChallengesCleared(TypedDict):
    """The left-over challenge records whose deletion was asked for."""

    ok: Literal[True]
    records: Annotated[list[str], Describe("The keys of the challenge records asked to be deleted.")]
    message: CallMessage


def _left_over(zone: ManagedResource) -> Change:
    """The domain's left-over ACME challenge records gone, each as last read."""

    name = normalized_hostname(zone.spec.get("zone"))
    found = find_zone(name)
    if found is None or not found.left_over:
        raise PolicyError("The domain holds no left-over challenge record.")
    if any(record.observed_only for record in found.left_over):
        raise PolicyError("HQ reads this domain through a connection that only observes, so it deletes nothing there.")
    if OperationRequest.objects.filter(action=OperationRequest.Action.RENEW, state__in=UNENDED).exists():
        raise PolicyError(
            "A certificate is being issued, and these may be its challenges. Ask again once it ends.", settles=True
        )

    def gone(record: Any) -> Declaration:
        spec = {
            "zone": name,
            "name": record.name,
            "record_type": "TXT",
            "content": record.content,
            "ttl": int(record.ttl or 1),
            "proxied": False,
        }
        # Switched off, so nothing applies it while its deletion waits.
        return Declaration(key=record.resource_key or suggest_key(DNS_RECORD_KIND, spec), spec=spec, enabled=False)

    return Change(
        kind=zone.kind,
        key=zone.key,
        before={"Challenge records": [f"{record.name} {record.content}" for record in found.left_over]},
        after={"Challenge records": []},
        label="Would be removed",
        declares=tuple(gone(record) for record in found.left_over),
    )


@transaction.atomic
def clear_challenges(command: OperationCommand, *, consented: Consented, change: Change) -> ChallengesCleared:
    """Delete each challenge record the change names, declaring first one HQ does not manage."""

    managing, keys = managed(), [each.key for each in change.declares]
    for each in change.declares:
        if managing.find(each.key) is None:
            save_managed_resource(
                ManagedResourceCommand(key=each.key, kind=each.kind, spec=dict(each.spec), enabled=False),
                consented=consented,
            )
        request_removal(command, consented=consented, current=managing.record(each.key))
    records = counted(len(keys), "left-over challenge record", "left-over challenge records")
    return {
        "ok": True,
        "records": keys,
        "message": ended(f"Deleting {records} from {change.declares[0].spec['zone']}"),
    }


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            RAISE_TLS,
            "Raise a domain's encryption mode and minimum TLS version to the strongest another domain uses.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            declare,
            managed(ZONE_KIND),
            change=Declares(ZONE_TLS_KIND, _raised),
            execution_notes=(
                "Read every domain's TLS settings as last read.",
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
            managed(ZONE_KIND),
            change=Declares(DNS_RECORD_KIND, _left_over),
            execution_notes=(
                "Read the domain's _acme-challenge TXT records as last read.",
                "Delete each at Cloudflare by its name and value, and no other record.",
            ),
            label="Delete left-over challenge records",
            verb="Delete challenge records",
            wants="delete the left-over challenge records of {target}",
        ),
    )
