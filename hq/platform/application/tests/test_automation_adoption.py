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

from django.test import SimpleTestCase
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

from ..automation_adoption import REJECT, judged, refusals
from ..automation_sources import queue_scan
from ..capabilities import capability_spec, enveloped, run_capability
from ..history import chains_made
from ..machines import Machine
from ..security import Capability, Principal, internal_principal, mcp_principal
from .consent import decided
from .procedures import APP, FIRST, SECOND, catalog, procedure
from .test_automation_sources import DOORBELL, ScanTestCase

ADOPT = "automation.source.adopt"
OPERATOR = Principal(
    "example-operator",
    "web",
    frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE, Capability.ADOPT_PLAYBOOKS}),
)

# The object id of a file whose content moved.
MOVED = "b" * 40


def taking(*names: str, **declared: Any) -> dict[str, Any]:
    """A change to one machine that must be given each input of ``names``, a text its sidecar bounds."""

    bounds = {name: {"pattern": "^[a-z0-9]+$", "max_length": 40} for name in names}
    terms = {"effect": "infrastructure_change", "hosts": [APP], "inputs": bounds, **declared}
    options = {name: {"type": "str", "required": True, "description": "What to take."} for name in names}
    return procedure("check", options=options, **terms)


class RefusedPlaybookTests(SimpleTestCase):
    def test_no_input_may_choose_what_runs_or_where_or_as_whom(self) -> None:
        self.assertEqual(refusals(catalog(taking("service"))), ())
        for name in ("playbook_path", "inventory", "extra_vars", "limit", "become"):
            with self.subTest(name):
                why = refusals(catalog(taking(name)))
                self.assertIn(f"The input {name} is an execution field", " ".join(why))

    def test_an_input_hq_could_not_hold_a_run_to_is_refused(self) -> None:
        lookahead = {"unit": {"pattern": "^(?=a)", "max_length": 8}}
        for found in (taking("model_config"), taking("_unit"), taking("unit", inputs=lookahead)):
            with self.subTest(found["declaration"]["inputs"]):
                self.assertIn("can't check the input", " ".join(refusals(catalog(found))))

    def test_every_problem_of_a_sidecar_is_said_at_once(self) -> None:
        wrong = procedure(
            "check", hosts=["App.Example.com"], effect="unknown", fixes=["example-unknown"], readings=["example.none"]
        )
        twin = procedure("twin", id="example.check", privilege="example.root")
        alike = procedure("other", id="example.che_ck"), procedure("third", id="example.che.ck")

        said = refusals(catalog(wrong, twin, *alike))

        for sidecar, whys in {
            "check": ("hosts", "effect", "example-unknown", "example.none", "the id example.check too"),
            "twin": ("privilege", "the id example.check too"),
            "other": ("ExampleCheCk",),
            "third": ("ExampleCheCk",),
        }.items():
            for why in whys:
                with self.subTest(sidecar, why=why):
                    named = [each for each in said if each.startswith(f"playbooks/{sidecar}.") and why in each]
                    self.assertEqual(len(named), 1, said)

    def test_only_a_change_for_named_hosts_whose_one_required_input_is_its_revision_previews_each_head(self) -> None:
        self.assertEqual(refusals(catalog(taking("revision", previews_head=True))), ())
        for refused in (
            taking("revision", previews_head=True, effect="read"),
            taking("revision", previews_head=True, hosts=[]),
            taking("revision", "mount", previews_head=True),
        ):
            with self.subTest(refused["declaration"]):
                self.assertTrue(refusals(catalog(refused)))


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
            return enveloped(
                run_capability(ADOPT, {"proposal": proposal, **named}, principal=principal, idempotency_key=key)
            )

    def reject(self, proposal: int, playbook: str = "", key: str = "example-reject") -> dict[str, Any]:
        payload = {"proposal": proposal, **({"playbook": playbook} if playbook else {})}
        return enveloped(run_capability(REJECT, payload, principal=OPERATOR, idempotency_key=key))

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
            return procedure("check", options={"cache": option})

        check = procedure("check")
        unsigned = {"verified": False, "reason": "unsigned", "author": ""}
        cases = {
            "unsigned": catalog(check, verification=unsigned),
            "roles/check/library": catalog(check, unpinned=[{"path": "roles/check/library", "kind": "plugins"}]),
            "ansible.cfg": catalog(check, unpinned=[{"path": "ansible.cfg", "kind": "config"}]),
            "playbooks/check.hq.yml": catalog(taking(type="str", required=True, description="The cache.")),
            "free-form": catalog(taking(type="dict", description="The cache.")),
        }
        for n, (why, found) in enumerate(cases.items()):
            with self.subTest(why):
                proposal = self.proposed({**found, "revision": str(n) * 40})
                self.assertIn(why, self.refused(self.adopt(proposal, key=f"example-adopt-{n}")))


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
            "a file every read may read": catalog(
                procedure("check"),
                moved={"group_vars/all.yml": MOVED},
                unpinned=[{"path": "group_vars", "kind": "variables"}],
            ),
            "a read's files": catalog(procedure("check"), moved={"roles/check/tasks/main.yml": MOVED}),
        }

        # Each at a commit of its own.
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

    def pinned(self) -> dict[str, Any]:
        from ..automation_adoption import operation_registry

        return dict(operation_registry())

    def waiting(self, proposal: int) -> dict[str, str]:
        from ..automation_adoption import judged

        return {change.key: change.change for change in judged(proposal).changes}

    def asked_at(self, playbook: str) -> str:
        """The commit a run of ``playbook`` asked now hands the worker."""

        machines = patch("hq.platform.application.playbook_reach.machine_catalog", return_value=(Machine(APP),))
        with machines:
            answer = enveloped(
                run_capability(
                    f"automation.example.{playbook}.run",
                    {"hosts": [APP], "parameters": {}},
                    principal=OPERATOR,
                    idempotency_key=f"example-run-{playbook}",
                )
            )
        self.assertTrue(answer.get("queued"), answer)
        return OperationRequest.objects.get(pk=answer["operation"]["id"]).input["revision"]

    def test_a_shared_role_changed_in_a_newer_commit_reaches_only_the_playbook_adopted_from_it(self):
        self.adopt(self.proposed(catalog(sharing("check"), sharing("other"))))
        other = self.pinned()["example.other"]
        newer = self.proposed(catalog(sharing("check"), sharing("other"), revision=SECOND, moved={self.ROLE: MOVED}))
        self.assertEqual(self.waiting(newer), {"example.check": "changed", "example.other": "changed"})

        answer = self.adopt(newer, key="example-adopt-check", playbook="example.check")

        self.assertTrue(answer["adopted"], answer)
        self.assertEqual(answer["widened"], ["The check procedure runs different files."])
        pinned = self.pinned()
        self.assertEqual((pinned["example.check"].revision, pinned["example.check"].files[self.ROLE]), (SECOND, MOVED))
        self.assertEqual(pinned["example.other"], other)
        self.assertEqual(
            self.asked_at("other"), FIRST, "the worker checks out the commit the playbook was adopted from"
        )
        self.assertEqual(self.waiting(newer), {"example.other": "changed"})

    def test_a_role_a_play_pulls_in_is_adopted_with_it_and_waits_only_once_a_commit_changes_it(self):
        """Even one another playbook lists, and one its scan first names after
        it was adopted with it."""

        lists, pulls = sharing("lists"), procedure("pulls", paths=["playbooks/group_vars/**"])
        self.adopt(self.proposed(catalog(lists, pulls)))
        pulls = {**pulls, "pulled_in": [self.ROLE]}

        def waiting(revision: str, **found: Any) -> list[str]:
            return [
                each.key for each in judged(self.proposed(catalog(lists, pulls, revision=revision, **found))).changes
            ]

        self.assertEqual(waiting(SECOND), [])
        self.assertEqual(waiting("3" * 40, moved={self.ROLE: MOVED}), ["example.lists", "example.pulls"])

    def test_a_rejected_playbook_stays_as_adopted_and_adopting_all_leaves_it(self):
        from ..automation_sources import standing

        self.adopt(self.proposed(catalog(sharing("check"), sharing("other"))))
        newer = self.proposed(catalog(sharing("check"), sharing("other"), revision=SECOND, moved={self.ROLE: MOVED}))

        self.assertTrue(self.reject(newer, "example.other")["rejected"])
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
    def test_adopting_a_changed_read_that_states_a_reading_has_hq_run_it_again(self):
        """A read the adopted commit changes is run on its machine, as HQ's
        own work caused by the adoption, so no reading stands as the playbook adopted
        before took it; one it leaves as it was, and a change that does more
        than read, run nothing."""

        with self.machines:
            self.adopt(self.proposed(catalog(*self.ADOPTED)))
            self.assertFalse(self.runs.exists(), "a first adoption reads nothing again")
            self.adopt(self.proposed(self.NEWER), key="example-adopt-2")

        self.assertEqual(
            [(run.resource.key, run.input["hosts"], run.input["revision"], run.instance) for run in self.runs],
            [("automation-example-health", [APP], SECOND, None)],
        )
        told = {
            (event.metadata.get("operation"), event.metadata.get("actor"))
            for line in chains_made(self.runs.get())
            for event in line.events
        }
        self.assertIn((ADOPT, OPERATOR.actor), told, "its page's chain leads to who adopted it")

    def test_an_adopter_who_may_not_run_the_read_adopts_and_asks_for_nothing(self):
        adopts_only = Principal("example-adopter", "web", frozenset({Capability.ADOPT_PLAYBOOKS}))
        with self.machines:
            self.adopt(self.proposed(catalog(*self.ADOPTED)))

            answer = self.adopt(self.proposed(self.NEWER), principal=adopts_only, key="example-adopt-2")

        self.assertTrue(answer["adopted"], answer)
        self.assertFalse(self.runs.exists())

    def test_a_playbook_previewed_at_each_head_waits_for_an_adopt_only_where_the_worker_reads_a_change(self):
        """Its commits are judged and played on the host, so one that changes
        nothing the worker runs or loads waits for its preview's approval alone."""

        previewed = taking("revision", previews_head=True)
        head = patch("hq.platform.application.automation_heads.source_head", return_value=FIRST)
        with self.machines, head as at:
            self.adopt(self.proposed(catalog(previewed)))
            for revision, path, waits in (
                ("2" * 40, "roles/journal/tasks/main.yml", False),
                ("3" * 40, "group_vars/all.yml", False),
                ("4" * 40, "playbooks/group_vars/all.yml", True),
                ("5" * 40, "roles/check/tasks/main.yml", True),
                ("6" * 40, "playbooks/check.yml", True),
            ):
                with self.subTest(path):
                    at.return_value = revision
                    proposal = self.proposed(catalog(previewed, revision=revision, moved={path: MOVED}))
                    changed = [change.key for change in judged(proposal).changes]
                    self.assertEqual(changed, ["example.check"] if waits else [])
                    self.assertEqual(self.runs.filter(input__parameters__revision=revision).exists(), not waits)
        self.assertEqual(self.adopted(), [FIRST])

    def test_deciding_a_playbooks_change_previews_its_head_as_hq(self):
        previewed = taking("revision", previews_head=True)
        with self.machines, patch("hq.platform.application.automation_heads.source_head", return_value=SECOND):
            self.adopt(self.proposed(catalog(previewed)))
            newer = taking("revision", previews_head=True, timeout_seconds=90)
            waiting = self.proposed(catalog(newer, revision=SECOND))
            self.assertFalse(self.runs.exists())
            self.assertTrue(self.reject(waiting)["rejected"])

        preview = self.runs.get()
        self.assertEqual((preview.requested_actor, preview.input["check"]), ("controller", True))
        self.assertEqual(preview.input["parameters"], {"revision": SECOND})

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
        moved={"roles/health/tasks/main.yml": MOVED},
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
            answer = enveloped(
                run_capability(
                    "automation.example.wipe.run",
                    {"hosts": [APP], "parameters": {}},
                    principal=mcp_principal(),
                    idempotency_key="example-wipe",
                )
            )
            self.assertEqual(answer.get("status"), "awaiting_approval", answer)
            held = ApprovalRequest.objects.get(pk=answer["approval"]["id"])
            self.assertEqual(ends(held), "")

            waiting = self.proposed(catalog(wipe, revision=SECOND, moved={"roles/wipe/tasks/main.yml": MOVED}))
            self.assertTrue(ends(held), "the held run says adopting the waiting scan ends it")
            (named,) = reviewed(scan_result(waiting)).ends
            self.assertIn(str(held.id), named[1])

            self.adopt(waiting, key="example-adopt-2")
            self.assertEqual(decided(held), ApprovalRequest.State.STALE)

        self.assertFalse(OperationRequest.objects.filter(action=OperationRequest.Action.RUN).exists())


class RetentionTests(AdoptionTestCase):
    def test_old_proposals_go_past_the_routine_window_but_the_newest_the_adopted_and_the_released_stay(self):
        from hq.domains.control_plane.playbook_models import SourceProposal

        from ..app_releases import Pulls
        from ..automation_adoption import prune_proposals

        adopted = self.proposed(catalog(procedure("check")))
        self.adopt(adopted)
        old = self.proposed(catalog(procedure("other"), revision=SECOND))
        released = self.proposed(catalog(procedure("other"), revision="4" * 40))
        newest = self.proposed(catalog(procedure("check"), revision="3" * 40))
        SourceProposal.objects.update(created_at=timezone.now() - timedelta(days=400))

        # What changed since a machine last released an app is read against the scan of that commit.
        pulls = Pulls(released={("example-box", "app"): "4" * 40})
        with patch("hq.platform.application.automation_adoption.pulls", return_value=pulls):
            prune_proposals()

        self.assertEqual(set(SourceProposal.objects.values_list("pk", flat=True)), {adopted, released, newest})
        self.assertNotIn(old, SourceProposal.objects.values_list("pk", flat=True))
