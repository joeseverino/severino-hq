"""An agent's change to a kind the public internet sees, or that stands behind access, waits for a person.

Which kinds those are is the provider's own declaration (``public_effect``, ``requires_approval``),
so a kind that gains it is held without anything here naming it.
"""

from itertools import count

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.testing import declare, managing_everything

from ..approval_subjects import DECLARATIONS
from ..capabilities import capability_registry, execute_capability, refused_now
from ..default_hold import may_be_held_by_default
from ..integration_specs import capability_schema
from ..security import Capability, Principal, could_hold
from .test_approvals import policy_document
from .writers import keyed

EVERYTHING = frozenset(str(capability) for capability in Capability)
# A declaration of each such kind, which a new one adds.
SPECS = {
    "cloudflare.dns_record": {
        "zone": "example.com",
        "name": "www.example.com",
        "record_type": "A",
        "content": "203.0.113.10",
    },
    "cloudflare.zone": {"zone": "example.com"},
    "cloudflare.zone_tls": {"zone": "example.com", "ssl": "strict", "min_tls_version": "1.2"},
    "cloudflare.workers_dev": {"account_id": "example", "worker": "example"},
    "cloudflare.access_names": {"account_id": "example", "app_id": "example", "removed": ["old.example.com"]},
    "tailscale.policy": {"document": policy_document()},
}
_keys = count()


def waiting_kinds() -> list[str]:
    return [kind for kind, provider in PROVIDERS.items() if provider.public_effect or provider.requires_approval]


def fresh_key() -> str:
    return f"example-{next(_keys)}"


def agent(actor: str) -> Principal:
    """An agent a person signed in, so nothing it asks for is refused for want of one."""

    return Principal(actor, "mcp", EVERYTHING, granted=EVERYTHING, person_key="example")


def declared(kind: str) -> ManagedResource:
    key = fresh_key()
    declare(key, kind, SPECS[kind])
    return ManagedResource.objects.get(key=key)


def record_payload(key: str, kind: str) -> dict:
    return {"key": key, "kind": kind, "spec": SPECS[kind], "enabled": True}


def least_payload(spec, fields: set[str]) -> dict:
    """A stated reason where the command takes one, and each other field it requires, a choice, chosen."""

    schema = capability_schema(spec)
    payload = {"reason": "Stated reason."} if "reason" in fields else {}
    for name in schema.get("required", ()):
        if name not in payload:
            if schema["properties"][name].get("type") != "boolean":
                raise AssertionError(f"{spec.name} requires {name}, which this test cannot fill in.")
            payload[name] = True
    return payload


def reaching_a_record() -> list[tuple[str, object, set[str]]]:
    """Every capability an agent could run that the default hold reaches and that names a record.

    Read from the registry, so one added later is held without this naming it.
    Adopting is left out: it makes HQ's copy equal what is live.
    """

    reached = []
    for spec in capability_registry():
        if spec.subject_resource != DECLARATIONS or not may_be_held_by_default(spec) or spec.copies_live:
            continue
        if not could_hold("mcp", spec.required_capabilities):
            continue
        fields = set(capability_schema(spec).get("properties", {}))
        if spec.target is None and "kind" not in fields:
            continue
        reached.append((spec.name, spec, fields))
    return reached


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class HoldTests(TestCase):
    def test_every_change_an_agent_asks_for_on_a_waiting_kind_waits(self):
        managing_everything()
        self.assertTrue(waiting_kinds() and reaching_a_record(), "nothing here for the hold to guard")
        for kind in waiting_kinds():
            for name, spec, fields in reaching_a_record():
                with self.subTest(kind=kind, capability=name):
                    ManagedResource.objects.filter(kind=kind).delete()
                    resource = declared(kind) if spec.target is not None else None
                    target = resource.key if resource else None
                    key = target or fresh_key()
                    # A write over the record moves something in it, or there is no change to hold.
                    written = {**record_payload(key, kind), "enabled": target is None}
                    payload = written if "spec" in fields else least_payload(spec, fields)

                    result = execute_capability(name, keyed(payload), principal=agent(key), target=target)

                    if target and spec.target.find(target) is None:
                        self.assertEqual(result["error"]["code"], "not_found")
                        continue
                    # A call its command refuses for this record is answered
                    # with that refusal and never held; any other waits.
                    refused = refused_now(spec, target or "", agent(key)) if target else None
                    self.assertEqual(
                        result.get("status") or result["error"]["message"],
                        refused.said if refused else "awaiting_approval",
                        result,
                    )
                    left = ManagedResource.objects.filter(kind=kind).values_list("pk", "generation")
                    self.assertEqual([*left], [(resource.pk, resource.generation)] if resource else [])
                    self.assertFalse(OperationRequest.objects.exists())
