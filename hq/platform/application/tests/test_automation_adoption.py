"""Adopting a proposal makes one scanned commit the catalog HQ runs
procedures from, and only a person adopts or rejects one: a commit GitHub did
not verify, or one carrying an Ansible configuration or plugins, is refused;
an agent's adoption is refused, never held, whatever its rule says; what a
person decides on marks each widening and each playbook HQ can't adopt; and
every process's commands follow the catalog without a restart.

Each catalog is in the bridge contract's ``SourceCatalog`` shape and arrives
the way a scan's does: HQ's ask, the worker's claim, and its report.
"""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, ReadRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.core.models import AuditLog

from ..automation_adoption import REJECT
from ..automation_sources import queue_scan
from ..capabilities import capability_spec, run_capability
from ..machines import Machine
from ..security import Capability, Principal, internal_principal, mcp_principal
from .consent import decided
from .test_automation_sources import DOORBELL, SOURCE, ScanTestCase

ADOPT = "automation.source.adopt"
OPERATOR = Principal(
    "example-operator",
    "web",
    frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE, Capability.ADOPT_PLAYBOOKS}),
)
FIRST, SECOND = "1" * 40, "2" * 40
APP = "app.example.com"


def procedure(name: str, *, effect: str = "read", privilege: str | None = None, **declared: Any) -> dict[str, Any]:
    """One procedure as the worker's scan reports it: a sidecar, its playbook and its role's argument spec."""

    writes = effect != "read"
    return {
        "sidecar": f"playbooks/{name}.hq.yml",
        "playbook": f"playbooks/{name}.yml",
        "declaration": {
            "id": f"example.{name}",
            "target_kinds": ["machine"],
            "effect": effect,
            "timeout_seconds": 60,
            "retry": "never" if writes else "safe",
            "recovery": ["Look at the machine."],
            **({"privilege": privilege} if privilege else {}),
            **declared,
        },
        "title": f"The {name} procedure",
        "roles": [
            {
                "role": name,
                "argument_spec": {
                    "options": {
                        "service": {
                            "type": "str",
                            "choices": ["web", "db"],
                            "default": "web",
                            "description": "The service.",
                        }
                    }
                },
            }
        ],
        "preconditions": ["The service is installed."] if writes else [],
        "verification": ["The service answers."] if writes else [],
        "problems": [],
    }


def catalog(*procedures: dict[str, Any], revision: str = FIRST, changed: str = "", **fields: Any) -> dict[str, Any]:
    """A commit holding ``procedures``, each file named by an object id; ``changed`` is a file whose content moved."""

    paths = sorted(
        {
            *(path for found in procedures for path in (found["sidecar"], found["playbook"])),
            *(f"roles/{role['role']}/tasks/main.yml" for found in procedures for role in found["roles"]),
            *([changed] if changed else []),
        }
    )
    return {
        "repository": SOURCE,
        "branch": "main",
        "revision": revision,
        "verification": {"verified": True, "reason": "valid", "author": "example-maintainer"},
        "procedures": list(procedures),
        "files": [{"path": path, "object": ("b" if path == changed else "a") * 40} for path in paths],
        "unpinned": [],
        # The worker logs in to the one machine as each profile its procedures run as.
        "reaches": [
            {"machine": APP, "profile": (found["declaration"] or {}).get("privilege") or "read"} for found in procedures
        ],
        **fields,
    }


class AdoptionTestCase(ScanTestCase):
    scans = 0

    def proposed(self, found: dict[str, Any]) -> int:
        """The proposal a scan reporting ``found`` made."""

        type(self).scans += 1
        with patch(DOORBELL), self.captureOnCommitCallbacks(execute=True):
            queue_scan(principal=internal_principal("controller"), once=f"example-scan-{self.scans}")
        claimed = self.claim()
        answer = self.report(
            claimed["operation"]["id"],
            claimed["resource"]["generation"],
            success=True,
            message="Found the procedures.",
            catalog=found,
        )
        self.assertEqual(answer.status, 200, answer.body)
        return OperationRequest.objects.get(pk=claimed["operation"]["id"]).result["proposal"]

    def adopt(
        self, proposal: int, principal: Principal = OPERATOR, key: str = "example-adopt", playbook: str = ""
    ) -> dict[str, Any]:
        named = {"playbook": playbook} if playbook else {}
        with self.captureOnCommitCallbacks(execute=True):
            return run_capability(
                ADOPT, {"proposal": proposal, **named}, principal=principal, idempotency_key=key
            ).answer

    def adopted(self) -> list[str]:
        from hq.domains.control_plane.playbook_models import AdoptedCatalog

        return list(AdoptedCatalog.objects.values_list("revision", flat=True))

    def refused(self, answer: dict[str, Any]) -> str:
        self.assertFalse(answer["ok"], answer)
        self.assertEqual(self.adopted(), [])
        return " ".join(answer["error"]["details"]["refused"])


class AdoptTests(AdoptionTestCase):
    def test_what_a_person_adopts_is_the_commands_every_process_and_agent_reads(self):
        from hq.platform.application.automation_adoption import forget, served

        from ..agent_registry import TOOLS_CHANGED

        heard: list[bool] = []

        def listening(*, aimed, **_):
            heard.append(aimed(mcp_principal()))

        TOOLS_CHANGED.connect(listening)
        self.addCleanup(TOOLS_CHANGED.disconnect, listening)
        check, other = "automation.example.check.run", "automation.example.other.run"
        first = self.proposed(catalog(procedure("check")))
        self.assertIsNone(capability_spec(check))

        self.assertTrue(self.adopt(first)["adopted"])
        self.assertEqual(heard, [True])
        self.assertIsNotNone(capability_spec(check))
        self.adopt(self.proposed(catalog(procedure("other"), revision=SECOND)), key="example-adopt-2")

        self.assertEqual((capability_spec(check), capability_spec(other) is not None), (None, True))
        # A process that read the catalog before another process adopted this one.
        forget()
        self.assertIsNone(capability_spec(other))
        with served():
            self.assertIsNotNone(capability_spec(other))

    def test_a_commit_hq_cannot_trust_or_run_whole_is_refused_saying_why(self):
        def taking(**option):
            found = procedure("check")
            found["roles"][0]["argument_spec"]["options"] = {"cache": option}
            return found

        check = procedure("check")
        unsigned = {"verified": False, "reason": "unsigned", "author": ""}
        cases = {
            "unsigned": catalog(check, verification=unsigned),
            "roles/check/library": catalog(check, unpinned=[{"path": "roles/check/library", "kind": "plugins"}]),
            "ansible.cfg": catalog(check, unpinned=[{"path": "ansible.cfg", "kind": "config"}]),
            "playbooks/check.hq.yml": catalog(taking(type="str", required=True, description="The cache.")),
            "free-form": catalog(taking(type="dict", description="The cache.")),
            "cache says nothing": catalog(taking(type="str", choices=["web"])),
            "example.unknown_reading": catalog(procedure("check", readings=["example.unknown_reading"])),
        }
        for n, (why, found) in enumerate(cases.items()):
            with self.subTest(why):
                proposal = self.proposed({**found, "revision": str(n) * 40})
                self.assertIn(why, self.refused(self.adopt(proposal, key=f"example-adopt-{n}")))

    def test_a_procedure_s_inputs_are_its_role_s_argument_spec_bounded_by_its_sidecar(self):
        bounded = procedure("check", inputs={"unit": {"pattern": "^[a-z]+$", "max_length": 8}})
        bounded["roles"][0]["argument_spec"]["options"] = {
            "unit": {"type": "str", "required": True, "description": "The unit to check."}
        }
        self.adopt(self.proposed(catalog(bounded)))
        machines = patch("hq.platform.application.playbook_reach.machine_catalog", return_value=(Machine(APP),))

        with machines:
            refused = run_capability(
                "automation.example.check.run",
                {"hosts": [APP], "parameters": {"unit": "Not-A-Unit"}},
                principal=OPERATOR,
            ).answer
            queued = run_capability(
                "automation.example.check.run", {"hosts": [APP], "parameters": {"unit": "web"}}, principal=OPERATOR
            ).answer

        self.assertEqual(refused["error"]["code"], "invalid_input", refused)
        self.assertTrue(queued.get("queued"), queued)


class ReviewTests(AdoptionTestCase):
    """What a person decides on: the commit read against the one adopted."""

    def review(self, proposal: int):
        from hq.domains.control_plane.playbook_models import SourceProposal

        from ..automation_sources import reviewed

        return reviewed(SourceProposal.objects.get(pk=proposal))

    def test_each_widening_is_marked_for_the_person_who_decides(self):
        self.adopt(self.proposed(catalog(procedure("check"))))
        widenings = {
            "a new write": catalog(procedure("check"), procedure("wipe", effect="destructive"), revision=SECOND),
            "a privilege": catalog(procedure("check", effect="infrastructure_change", privilege="example.root")),
            "a file every procedure may read": catalog(
                procedure("check"), changed="group_vars/all.yml", unpinned=[{"path": "group_vars", "kind": "variables"}]
            ),
            "a read's files": catalog(procedure("check"), changed="roles/check/tasks/main.yml"),
        }

        # Each at a commit of its own, as a change to any file is.
        for index, (widening, found) in enumerate(widenings.items(), start=2):
            with self.subTest(widening=widening):
                shown = self.review(self.proposed({**found, "revision": str(index) * 40}))

                self.assertTrue(shown.unmarked or any(group.widens for group in shown.preview.groups))
        self.assertEqual(self.adopted(), [FIRST])


def sharing(name: str, role: str = "common") -> dict[str, Any]:
    """A procedure whose one role is ``role``, which another procedure may run too."""

    found = procedure(name)
    found["roles"][0]["role"] = role
    return found


class PlaybookByPlaybookTests(AdoptionTestCase):
    """A person adopts or rejects each playbook a scan changes on its own:
    each adopted playbook runs from the commit it was adopted from, and the
    rest stay as adopted."""

    ROLE = "roles/common/tasks/main.yml"

    def reject(self, proposal: int, playbook: str, key: str = "example-reject") -> dict[str, Any]:
        payload = {"proposal": proposal, "playbook": playbook}
        return run_capability(REJECT, payload, principal=OPERATOR, idempotency_key=key).answer

    def pinned(self) -> dict[str, Any]:
        from ..automation_adoption import procedures

        return {found.id: found for found in procedures()}

    def waiting(self, proposal: int) -> dict[str, str]:
        from ..automation_adoption import judged

        return {change.key: change.change for change in judged(proposal).changes}

    def asked_at(self, playbook: str) -> str:
        """The commit a run of ``playbook`` asked now hands the worker."""

        machines = patch("hq.platform.application.playbook_reach.machine_catalog", return_value=(Machine(APP),))
        with machines:
            answer = run_capability(
                f"automation.example.{playbook}.run",
                {"hosts": [APP], "parameters": {}},
                principal=OPERATOR,
                idempotency_key=f"example-run-{playbook}",
            ).answer
        self.assertTrue(answer.get("queued"), answer)
        return OperationRequest.objects.get(pk=answer["operation"]["id"]).input["revision"]

    def test_a_shared_role_changed_in_a_newer_commit_reaches_only_the_playbook_adopted_from_it(self):
        from ..automation_runs import operation_registry

        self.adopt(self.proposed(catalog(sharing("check"), sharing("other"))))
        newer = self.proposed(catalog(sharing("check"), sharing("other"), revision=SECOND, changed=self.ROLE))
        self.assertEqual(self.waiting(newer), {"example.check": "changed", "example.other": "changed"})

        answer = self.adopt(newer, key="example-adopt-check", playbook="example.check")

        self.assertTrue(answer["adopted"], answer)
        self.assertTrue(answer["widened"], "its new role files are said")
        self.assertFalse([said for said in answer["widened"] if not said.startswith("The check procedure ")])
        pinned = self.pinned()
        self.assertEqual(
            (pinned["example.check"].revision, pinned["example.check"].files[self.ROLE]), (SECOND, "b" * 40)
        )
        self.assertEqual(
            (pinned["example.other"].revision, pinned["example.other"].files[self.ROLE]), (FIRST, "a" * 40)
        )
        self.assertEqual(operation_registry()["example.check"].revision, SECOND)
        self.assertEqual(
            self.asked_at("other"), FIRST, "the worker checks out the commit the playbook was adopted from"
        )
        self.assertEqual(self.waiting(newer), {"example.other": "changed"})

    def test_a_rejected_playbook_stays_as_adopted_and_adopting_all_leaves_it(self):
        from ..automation_sources import standing

        self.adopt(self.proposed(catalog(sharing("check"), sharing("other"))))
        newer = self.proposed(catalog(sharing("check"), sharing("other"), revision=SECOND, changed=self.ROLE))

        ReadRequest.objects.all().delete()

        self.assertTrue(self.reject(newer, "example.other")["rejected"])
        self.assertTrue(ReadRequest.objects.filter(kind=REPOSITORY_KIND).exists(), "its sweep previews the head")
        self.assertFalse(self.reject(newer, "example.other", key="example-reject-again")["rejected"])
        for playbook in ("example.other", "example.missing"):
            refused = self.adopt(newer, key=f"adopt-{playbook}", playbook=playbook)
            self.assertEqual(refused["error"]["code"], "precondition", refused)

        self.assertEqual(self.waiting(newer), {"example.check": "changed"})
        self.adopt(newer, key="example-adopt-rest")
        self.assertEqual(
            {key: found.revision for key, found in self.pinned().items()},
            {
                "example.check": SECOND,
                "example.other": FIRST,
            },
        )
        self.assertIsNone(standing().pending, "nothing of it waits")

    def test_adopting_a_removed_playbook_removes_it_and_leaves_the_rest(self):
        from hq.domains.control_plane.models import ManagedResource

        def records() -> set[str]:
            return set(ManagedResource.objects.filter(kind="automation.operation").values_list("key", flat=True))

        self.adopt(self.proposed(catalog(procedure("check"), procedure("other"))))
        # Each adopted playbook has its record before anything runs it.
        self.assertEqual(records(), {"automation-example-check", "automation-example-other"})
        newer = self.proposed(catalog(procedure("check"), revision=SECOND))
        self.assertEqual(self.waiting(newer), {"example.other": "removed"})

        self.adopt(newer, key="example-adopt-removal", playbook="example.other")

        self.assertEqual({key: found.revision for key, found in self.pinned().items()}, {"example.check": FIRST})
        self.assertIsNone(capability_spec("automation.example.other.run"))
        self.assertEqual(records(), {"automation-example-check"})


class ReadAgainTests(AdoptionTestCase):
    def test_adopting_a_changed_read_that_states_a_reading_runs_it_again_as_the_adopter(self):
        """A read the adopted commit changes is run on its machine, asked by
        whoever adopted it, so no reading stands as the playbook adopted
        before took it; one it leaves as it was, and a change that does more
        than read, run nothing."""

        with self.machines:
            self.adopt(self.proposed(catalog(*self.ADOPTED)))
            self.assertFalse(self.runs.exists(), "a first adoption reads nothing again")
            self.adopt(self.proposed(self.NEWER), key="example-adopt-2")

        self.assertEqual(
            [(run.resource.key, run.input["hosts"], run.input["revision"], run.requested_actor) for run in self.runs],
            [("automation-example-health", [APP], SECOND, OPERATOR.actor)],
        )
        made = AuditLog.objects.get(object_id=str(self.runs.get().pk), action=AuditLog.Action.CREATED)
        self.assertEqual(made.metadata.get("operation"), ADOPT, "its page's chain is the adoption's")

    def test_a_machine_another_run_holds_leaves_the_read_unasked_and_the_adoption_says_why(self):
        with self.machines:
            self.adopt(self.proposed(catalog(*self.ADOPTED)))
            asked = run_capability(
                "automation.example.other.run",
                {"hosts": [APP], "parameters": {}},
                principal=OPERATOR,
                idempotency_key="example-run-other",
            ).answer
            self.assertTrue(asked.get("queued"), asked)

            answer = self.adopt(self.proposed(self.NEWER), key="example-adopt-2")

        self.assertTrue(answer["adopted"], answer)
        self.assertNotEqual(answer["message"], "Adopted.", "it says why the read was not asked")
        self.assertEqual([run.resource.key for run in self.runs], ["automation-example-other"])

    def test_an_adopter_who_may_not_run_the_read_adopts_and_asks_for_nothing(self):
        adopts_only = Principal("example-adopter", "web", frozenset({Capability.ADOPT_PLAYBOOKS}))
        with self.machines:
            self.adopt(self.proposed(catalog(*self.ADOPTED)))

            answer = self.adopt(self.proposed(self.NEWER), principal=adopts_only, key="example-adopt-2")

        self.assertTrue(answer["adopted"], answer)
        self.assertFalse(self.runs.exists())

    health = procedure("health", readings=["host.health"])
    other = procedure("other", readings=["host.health"])
    writes = procedure("writes", effect="infrastructure_change", readings=["host.health"])
    ADOPTED = (health, other, writes)
    # The health read's role and the change's terms moved; the other read is as it was.
    NEWER = catalog(
        health,
        other,
        {**writes, "declaration": {**writes["declaration"], "timeout_seconds": 120}},
        revision=SECOND,
        changed="roles/health/tasks/main.yml",
    )

    @property
    def runs(self):
        return OperationRequest.objects.filter(action=OperationRequest.Action.RUN)

    @property
    def machines(self):
        return patch("hq.platform.application.playbook_reach.machine_catalog", return_value=(Machine(APP),))


class StaleRunTests(AdoptionTestCase):
    def test_a_held_run_goes_stale_when_its_procedure_is_adopted_anew(self):
        """While a scan that changes its playbook waits, a held run says
        adopting it ends the run, and the scan names the run; once adopted,
        its press settles it stale."""

        from ..approval_review import ends
        from ..automation_adoption import scan_result
        from ..automation_sources import reviewed

        wipe = procedure("wipe", effect="destructive")
        self.adopt(self.proposed(catalog(wipe)))
        machines = patch("hq.platform.application.playbook_reach.machine_catalog", return_value=(Machine(APP),))
        with machines:
            answer = run_capability(
                "automation.example.wipe.run",
                {"hosts": [APP], "parameters": {}},
                principal=mcp_principal(),
                idempotency_key="example-wipe",
            ).answer
            self.assertEqual(answer.get("status"), "awaiting_approval", answer)
            held = ApprovalRequest.objects.get(pk=answer["approval"]["id"])
            self.assertEqual(ends(held), "")

            waiting = self.proposed(catalog(wipe, revision=SECOND, changed="roles/wipe/tasks/main.yml"))
            self.assertTrue(ends(held), "the held run says adopting the waiting scan ends it")
            (named,) = reviewed(scan_result(waiting)).ends
            self.assertIn(str(held.id), named[1])

            self.adopt(waiting, key="example-adopt-2")
            self.assertEqual(decided(held), ApprovalRequest.State.STALE)

        self.assertFalse(OperationRequest.objects.filter(action=OperationRequest.Action.RUN).exists())


class RetentionTests(AdoptionTestCase):
    def test_old_proposals_go_past_the_routine_window_but_the_newest_and_the_adopted_stay(self):
        from hq.domains.control_plane.playbook_models import SourceProposal

        from ..automation_adoption import prune_proposals

        adopted = self.proposed(catalog(procedure("check")))
        self.adopt(adopted)
        old = self.proposed(catalog(procedure("other"), revision=SECOND))
        newest = self.proposed(catalog(procedure("check"), revision="3" * 40))
        SourceProposal.objects.update(created_at=timezone.now() - timedelta(days=400))

        prune_proposals()

        self.assertEqual(set(SourceProposal.objects.values_list("pk", flat=True)), {adopted, newest})
        self.assertNotIn(old, SourceProposal.objects.values_list("pk", flat=True))
