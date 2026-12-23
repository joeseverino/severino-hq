"""What the approval gate promises, written as the promises.

A credential on its own must not be able to change a gated kind. Each test is
one property that has to hold for that, and would fail quietly if it did not.
"""

import copy
import json
import pickle
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource
from hq.platform.core.testing import operator

from .. import approvals
from ..approvals import APPROVE, MAX_PENDING_PER_ACTOR, Approval, Approved
from ..capabilities import command_spec, execute_approved, execute_capability, validate_command
from ..held_answer import pending
from ..infrastructure import save_adopted
from ..sealing import Sealed, sealer
from ..security import (
    Principal,
    cli_principal,
    mcp_principal,
    web_principal,
)
from .consent import pressed
from .writers import keyed

POLICY_KEY = "access-policy"
GATED_KIND = "tailscale.policy"


def policy_document(who: str = "group:example") -> str:
    """A neutral access policy, as a document rather than as fields."""

    return json.dumps(
        {
            "tagOwners": {"tag:example": ["autogroup:admin"]},
            "grants": [{"src": [who], "dst": ["tag:example"], "ip": ["*"]}],
        },
        indent=2,
    )


def declare_policy(document: str = "") -> ManagedResource:
    """The declaration as it exists before anything asks to change it.

    Adopted rather than authored, which is how the real one arrives: the sweep
    reads the live policy and records it, so the declaration starts equal to the
    world. It is also the one write of a gated kind that needs no approval, for
    exactly that reason.
    """

    from hq.platform.application.inventory_testing import store

    from ..adoption import found_live

    spec = {"document": document or policy_document()}
    store(GATED_KIND, {"record": "policy", **spec})
    live = found_live(GATED_KIND, spec)
    assert live is not None
    save_adopted(live, key=POLICY_KEY, principal=cli_principal())
    return ManagedResource.objects.get(key=POLICY_KEY)


def update_payload(document: str) -> dict:
    return {
        "key": POLICY_KEY,
        "kind": GATED_KIND,
        "spec": {"document": document},
        "enabled": True,
    }


def reconcile_payload(key: str = "once") -> dict:
    return {"idempotency_key": key, "reason": "Stated reason for the change."}


def an_operator(username: str = "operator") -> Principal:
    user = operator(username=username)
    return web_principal(user)


class HeldRequestTests(TestCase):
    """A credential may ask. Asking is all it may do."""

    def setUp(self):
        from hq.platform.core.testing import managing_everything

        managing_everything()
        declare_policy()

    def test_a_caller_cannot_bury_the_queue_it_is_waiting_on(self):
        for index in range(MAX_PENDING_PER_ACTOR):
            answer = execute_capability(
                "infrastructure.resource.update",
                keyed(update_payload(policy_document(f"group:example{index}"))),
                principal=mcp_principal(),
                target=POLICY_KEY,
            )
            self.assertTrue(answer["ok"], answer)

        refused = execute_capability(
            "infrastructure.resource.update",
            keyed(update_payload(policy_document("group:one-too-many"))),
            principal=mcp_principal(),
            target=POLICY_KEY,
        )

        self.assertEqual(refused["error"]["code"], "too_many_pending_approvals")
        self.assertEqual(ApprovalRequest.objects.count(), MAX_PENDING_PER_ACTOR)

    def held(self):
        answer = execute_capability(
            "infrastructure.resource.reconcile",
            reconcile_payload(),
            principal=mcp_principal(),
            target=POLICY_KEY,
        )
        self.assertTrue(answer["ok"], answer)
        return ApprovalRequest.objects.get()

    def test_an_operator_who_shares_the_requesting_name_is_refused(self):
        held = self.held()

        refused = pressed(APPROVE, approval_id=str(held.id), principal=an_operator(held.requested_actor))
        self.assertEqual(refused["error"]["code"], "forbidden")

    def test_the_sweep_leaves_a_live_request_and_marks_one_nobody_answered_lapsed(self):
        from ..approvals import lapse_expired

        held = self.held()

        self.assertEqual(lapse_expired(), 0)
        self.assertEqual(pending(principal=cli_principal()), (held,))

        def decided_meanwhile(row):
            return bool(ApprovalRequest.objects.filter(pk=row.pk).update(state="rejected", decided_at=timezone.now()))

        with patch("hq.platform.application.approvals.ended_under", side_effect=decided_meanwhile):
            self.assertEqual(lapse_expired(), 0, "a decision taken meanwhile was overwritten")
        held.expires_at = timezone.now() - timezone.timedelta(minutes=1)
        held.state, held.decided_at = ApprovalRequest.State.PENDING, None
        held.save(update_fields=("expires_at", "state", "decided_at"))

        self.assertEqual(lapse_expired(), 1)
        held.refresh_from_db()
        self.assertEqual(held.state, ApprovalRequest.State.EXPIRED)

    def test_running_a_change_approved_takes_a_persons_approval_not_a_principal(self):
        name, wanted = "infrastructure.resource.update", update_payload(policy_document("group:else"))
        payload = keyed(wanted)
        # A real one, as a person's approval hands it over, to copy and pickle.
        asked = execute_capability(name, payload, principal=mcp_principal(), target=POLICY_KEY)
        with patch.object(approvals, "execute_approved", return_value={"ok": True}) as handed:
            pressed(APPROVE, approval_id=asked["approval"]["id"], principal=an_operator())
        (real,) = handed.call_args.args
        spec = command_spec(name)
        fields = {
            "spec": spec,
            "command": validate_command(spec, wanted, POLICY_KEY),
            "target": POLICY_KEY,
            "acting": replace(mcp_principal(), approved_by="operator"),
            "sent": frozenset(payload),
        }
        seal, _unseal = sealer(Approved, Approval)
        forged = {
            "called": Approved,
            "duck-typed": lambda: SimpleNamespace(**fields),
            "bare": lambda: object.__new__(Approved),
            "sealed elsewhere": lambda: seal(Approval(**fields)),
            "copied": lambda: copy.copy(real),
            "pickled": lambda: pickle.loads(pickle.dumps(real)),
        }
        for way, forge in forged.items():
            with self.subTest(way=way), self.assertRaises(TypeError):
                execute_approved(forge())
        self.assertEqual(ManagedResource.objects.get(key=POLICY_KEY).spec["document"], policy_document())
        # Nor is a real one given a field of its own.
        with self.assertRaises(AttributeError):
            real.carried = "else"
        with self.assertRaises(TypeError):
            type("Fielded", (Sealed,), {"__slots__": ("carried",)})

        execute_approved(real)
        self.assertEqual(ManagedResource.objects.get(key=POLICY_KEY).spec["document"], policy_document("group:else"))
