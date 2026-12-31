"""What HQ promises a caller holds on every door it reaches HQ through: the
machine API, MCP, the operator's ``hq_call`` and an extension's call
(``doors.py`` drives each through its own client)."""

import base64
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import combinations_with_replacement
from typing import Annotated
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import connection
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from pydantic import Field

from hq.domains.assets.models import Asset
from hq.domains.calendars.feeds import ADD
from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule, ManagedResource, OperationRequest
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.domains.receipts.services import ReceiptFile
from hq.domains.receipts.validation import MAX_RECEIPT_BYTES
from hq.platform.application import agent_activity, agent_limits
from hq.platform.application.approvals import APPROVE
from hq.platform.application.capabilities import command_spec, run_capability
from hq.platform.application.command_fields import NonEmpty, RequiredText, Upload
from hq.platform.application.connections.reachable import ConnectionInstance, ConnectionSpec
from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation
from hq.platform.application.history import near
from hq.platform.application.integration_specs import CapabilitySpec
from hq.platform.application.integration_testing import commands_registered, override_integration_graph
from hq.platform.application.integrations import compile_integration_graph
from hq.platform.application.linked_accounts import bind_sign_in, sign_in_subject
from hq.platform.application.plugin_testing import offering
from hq.platform.application.request import context as request_context
from hq.platform.application.resources import list_resource
from hq.platform.application.role_choices import Role
from hq.platform.application.sealed_secrets_testing import SEAL_PUBLIC_KEY
from hq.platform.application.security import subject_of, web_principal
from hq.platform.application.tests import sentinel
from hq.platform.application.tests.command_examples import site_server
from hq.platform.application.tests.consent import pressed
from hq.platform.application.tests.host_only import host_only
from hq.platform.application.tests.procedures import APP, DB, RESTART, RESTART_RUN, Supply, manifest, run_payload
from hq.platform.core import database
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.models import AgentAccess, AuditLog, IdempotencyRecord
from hq.platform.core.network import host_of
from hq.platform.core.testing import (
    GROUPS_GIVE_ROLES,
    declare,
    managing_everything,
    operator,
    person,
    resolving,
    run_ended,
)
from hq.platform.core.tests import audit_rows

from ..testing import ContractClient
from .doors import API, MCP, OPERATOR, SDK, SHELL, Api, At, Caller, at_the_door, each_door, posting, rpc
from .tokens import ISSUER, granted

WRITER = Caller("example-agent", "read write_projects write_assets")
OTHER_WRITER = Caller("example-other", "read write_projects")
ASKER = Caller("example-automation", "read manage_infrastructure")
OTHER = Caller("example-other", "read manage_infrastructure")
READER = Caller("example-automation", "read")
AUDITOR = Caller("example-automation", "read read_audit_log")
SUBSCRIBER = Caller("example-agent", "read write_calendar manage_infrastructure")
PERSON = "3f1c2b7e-5a4d-4e8b-9c1a-0d2e3f4a5b6c"
PROJECT = {"name": "Once", "slug": "once", "status": "active"}
WORKER = "example-worker"
CLAIMS = (("automation.operation", "run"),)
LOGS = "example.service_logs"
TASK = {
    "host": APP,
    "task": "Restart the service",
    "outcome": "changed",
    "message": "Restarted.",
    "warnings": [],
    "data": "",
}
# The reads an agent follows a playbook's run by, and the doors that carry them;
# a supplied playbook's call is not in the committed document.
FOLLOWS = ("describe_resources", "list_resource", "get_resource", "describe_capabilities")
UNDOCUMENTED = (Api(documented=False), MCP, SDK)
# The table a write looks its retry key up in.
KEYS = IdempotencyRecord._meta.db_table


class AnUpdateKeepsTests(TestCase):
    def setUp(self):
        at_the_door(self)
        Project.objects.create(name="HQ", slug="example-hq", status=Project.Status.ACTIVE, notes="Kept.")
        Asset.objects.create(item_name="Example box", slug="example-box", notes="Kept.", business_use_percentage=40)

    def test_an_update_sent_some_fields_keeps_the_rest(self):
        for caller in (WRITER, OPERATOR):
            for door in each_door(self, caller):
                with door:
                    renamed = door.capability(
                        "project.update", {"name": "Renamed", "idempotency_key": "a"}, target="example-hq"
                    )
                    costed = door.capability(
                        "asset.update",
                        # A field sent is set, even to its default.
                        {"total_cost": "12.00", "business_use_percentage": 100, "idempotency_key": "b"},
                        target="example-box",
                    )

                    self.assertTrue(renamed["ok"], renamed)
                    self.assertTrue(costed["ok"], costed)
                    project = Project.objects.get(slug="example-hq")
                    self.assertEqual((project.name, project.status, project.notes), ("Renamed", "active", "Kept."))
                    asset = Asset.objects.get(slug="example-box")
                    self.assertEqual(
                        (asset.total_cost, asset.item_name, asset.notes, asset.business_use_percentage),
                        (Decimal("12.00"), "Example box", "Kept.", 100),
                    )

    def test_a_call_is_refused_once_what_it_read_was_changed_and_runs_after_hq_only_observed_it(self):
        apply = "infrastructure.resource.reconcile"
        CapabilityRule.objects.create(subject=ASKER.client, capability=apply, rule="allow")
        managing_everything()
        spec = {"domain": "app.example.com", "answer": "192.0.2.1"}
        record = declare("example-app", "adguard.rewrite", spec)
        read = record.updated_at.isoformat()
        for caller in (ASKER, OPERATOR):
            for door in each_door(self, caller):
                with door:

                    def applied(key, door=door):
                        return door.capability(
                            apply, {"idempotency_key": key}, target=record.key, expected_updated_at=read
                        )

                    self.assertTrue(applied("a")["ok"])
                    claimed = claim_next_operation(WORKER, capabilities=(("adguard.rewrite", "reconcile"),))
                    report = ControllerReport(success=True, observed_generation=record.generation)
                    report_operation(claimed["operation"]["id"], report, controller_id=WORKER)
                    # Django names every date of the record beside what it is given.
                    seen = {"last_observed_at": timezone.now()}
                    ManagedResource.objects.update_or_create(key=record.key, defaults=seen)
                    after = applied("b")
                    self.assertTrue(after["ok"], after)

                    record.save(update_fields=["enabled"])
                    self.assertEqual(applied("c")["error"]["code"], "conflict")


@override_settings(SEVERINO_SITE_HOST="hq.example.com")
class CancelAndWithdrawTests(TestCase):
    """An asker's way out: it cancels a run it asked for that nothing has
    claimed, and withdraws a request it no longer wants, and no other caller
    can do either."""

    def setUp(self):
        at_the_door(self)
        self.supply = Supply(self, manifest())
        self.person = web_principal(operator())

    def held(self, door):
        asked = door.capability(RESTART_RUN, run_payload() | {"idempotency_key": "example-ask"})
        self.assertEqual(asked.get("status"), "awaiting_approval", asked)
        return asked["approval"]["id"]

    def test_an_asker_cancels_its_approved_run_and_no_other_caller_can(self):
        for door in each_door(self, ASKER):
            with door:
                approved = pressed(APPROVE, approval_id=self.held(door), principal=self.person)
                run_id = approved["result"]["operation"]["id"]
                cancel = {"operation_id": run_id}

                other = door.as_(OTHER).capability("automation.run.cancel", cancel | {"idempotency_key": "c1"})
                self.assertEqual(other["error"]["code"], "not_found", other)
                self.assertEqual(OperationRequest.objects.get(pk=run_id).state, OperationRequest.State.QUEUED)

                cancelled = door.capability("automation.run.cancel", cancel | {"idempotency_key": "c2"})
                self.assertTrue(cancelled["ok"], cancelled)
                self.assertEqual(OperationRequest.objects.get(pk=run_id).state, OperationRequest.State.CANCELLED)
                self.assertIsNone(claim_next_operation(WORKER, capabilities=CLAIMS)["operation"])

    def test_an_asker_withdraws_its_held_request_and_no_other_caller_can(self):
        for door in each_door(self, ASKER):
            with door:
                held_id = self.held(door)
                back = {"approval_id": held_id}

                other = door.as_(OTHER).capability("approval.withdraw", back | {"idempotency_key": "w1"})
                self.assertEqual(other["error"]["code"], "not_found", other)
                self.assertEqual(ApprovalRequest.objects.get(pk=held_id).state, ApprovalRequest.State.PENDING)

                withdrawn = door.capability("approval.withdraw", back | {"idempotency_key": "w2"})
                self.assertTrue(withdrawn["ok"], withdrawn)
                self.assertEqual(ApprovalRequest.objects.get(pk=held_id).state, ApprovalRequest.State.WITHDRAWN)


class AMaskKeepsItsFieldsTests(TestCase):
    def setUp(self):
        at_the_door(self)

    def test_a_read_answers_only_the_fields_it_is_asked_for(self):
        project = Project.objects.create(name="Masked", slug="masked")
        Asset.objects.create(item_name="Example asset", slug="example-asset").related_projects.add(project)
        for caller in (READER, OPERATOR):
            for door in each_door(self, caller, "get_resource", "list_resource"):
                with door:
                    asked = ["slug", "relationships.assets"]
                    one = door("get_resource", name="projects", identifier="masked", fields=asked)
                    page = door("list_resource", name="projects", fields=["slug"])

                    self.assertEqual(
                        {**one, "ok": True},
                        {"ok": True, "slug": "masked", "relationships": {"assets": ["example-asset"]}},
                    )
                    self.assertEqual((page["count"], page["items"]), (1, [{"slug": "masked"}]))


class OneRetryKeyTests(TestCase):
    def setUp(self):
        at_the_door(self)

    def test_a_retry_by_any_door_acts_once(self):
        for first in each_door(self, WRITER):
            with first:
                made = first.capability("project.create", PROJECT | {"idempotency_key": "example-once"})
                self.assertTrue(made["ok"], made)
                written = AuditLog.objects.get(object_type="Project").metadata
                through = first.name if first.door in (API, MCP) else "mcp"
                self.assertEqual((written["actor"], written["interface"]), (WRITER.client, through))
                for again in each_door(self, WRITER):
                    with again:
                        answer = again.capability("project.create", PROJECT | {"idempotency_key": "example-once"})

                        self.assertTrue(answer["ok"], answer)
                        self.assertEqual(answer["project"]["slug"], "once")
                        self.assertEqual(Project.objects.filter(slug="once").count(), 1)

        # The API answers the retry as it did the first call, to the byte, and says it is one.
        call = {"data": json.dumps({"payload": PROJECT}), "content_type": "application/json"}
        headers = WRITER.bearer() | {"Idempotency-Key": "example-once"}
        ran, again = (
            ContractClient().post("/api/v2/capabilities/project.create/", headers=headers, **call) for _ in range(2)
        )
        self.assertEqual((ran.status_code, again.content), (200, ran.content))
        self.assertEqual([answer.get("Idempotency-Replayed") for answer in (ran, again)], [None, "true"])

    def test_a_change_without_a_key_of_its_shape_acts_on_nothing_and_only_the_shell_is_not_asked(self):
        for door in each_door(self, WRITER):
            for key in (None, "", "has a space", "x" * 129, 7):
                with door:
                    keyed = {} if key is None else {"idempotency_key": key}
                    answer = door.capability("project.create", PROJECT | keyed)

                    code = "idempotency_key_required" if key is None else "invalid_idempotency_key"
                    self.assertEqual(answer["error"]["code"], code, (key, answer))
                    self.assertFalse(Project.objects.exists())
        for door in each_door(self, OPERATOR):
            with door:
                self.assertTrue(door.capability("project.create", PROJECT)["ok"])

    def test_a_key_is_its_callers_and_names_one_request(self):
        for door in each_door(self, WRITER):
            with door:
                first = door.capability("project.create", PROJECT | {"idempotency_key": "example-once"})
                other = door.capability(
                    "project.create", PROJECT | {"slug": "other", "idempotency_key": "example-once"}
                )
                theirs = door.as_(OTHER_WRITER).capability(
                    "project.create", PROJECT | {"slug": "theirs", "idempotency_key": "example-once"}
                )

                self.assertTrue(first["ok"], first)
                self.assertEqual(other["error"]["code"], "idempotency_conflict", other)
                self.assertTrue(theirs["ok"], theirs)
                self.assertEqual(sorted(Project.objects.values_list("slug", flat=True)), ["once", "theirs"])


class RetryKeyRaceTests(TransactionTestCase):
    """Each write runs on a thread with a database connection of its own,
    against the WAL SQLite file production writes (``hq/platform/core/file_clones.py``)."""

    def setUp(self):
        at_the_door(self)

    def test_two_writes_at_once_by_any_two_doors_with_one_key_act_once(self):
        """The narrowest overlap: one write has looked its key up and found
        nothing when the other runs and commits whole."""

        pairs = combinations_with_replacement(each_door(self, WRITER), 2)
        for count, (late_door, early_door) in enumerate(pairs):
            slug, key = f"once-{count}", f"example-race-{count}"
            looked, done = threading.Event(), threading.Event()

            def looking_up(execute, sql, params, many, context, looked=looked, done=done):
                ran = execute(sql, params, many, context)
                if KEYS in sql and not looked.is_set():
                    looked.set()
                    # Holding the lock from the start, the other write could
                    # not run until this one ends: no overlap to wait for.
                    if not database.holds_write_lock():
                        done.wait(30)
                return ran

            def write(door, *, late, slug=slug, key=key, looked=looked, done=done, looking_up=looking_up):
                try:
                    if not late:
                        looked.wait(30)
                    with connection.execute_wrapper(looking_up) if late else nullcontext():
                        return door.capability("project.create", PROJECT | {"slug": slug, "idempotency_key": key})
                finally:
                    if not late:
                        done.set()
                    connection.close()

            with (
                self.subTest(doors=[late_door.name, early_door.name]),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                written = [pool.submit(write, late_door, late=True), pool.submit(write, early_door, late=False)]
                for answer in (each.result() for each in written):
                    self.assertTrue(answer["ok"], answer)
                    self.assertEqual(answer["project"]["slug"], slug)
                self.assertEqual(Project.objects.filter(slug=slug).count(), 1)
                self.assertTrue(looked.is_set())


def _named(text, among):
    """The one resource a sentence names, as a caller reads it: a quoted name that is a resource."""

    named = {word for word in re.findall(r"`([^`]+)`", text) if word in among}
    assert len(named) == 1, (text, named)
    return named.pop()


def _work(*events):
    """The automation worker's turn, through its own door: claim the queued run and report how it went."""

    claimed = claim_next_operation(WORKER, capabilities=CLAIMS)
    operation = OperationRequest.objects.get(pk=claimed["operation"]["id"])
    run_ended(str(operation.pk), WORKER, events=events, message="Restarted.")
    return str(operation.pk)


@override_settings(SEVERINO_SITE_HOST="hq.example.com")
class AutomationLoopTests(TestCase):
    """A playbook asked for the whole way round: a change is held, and its
    hold, then its run, are read by id; a read runs unheld. A caller that knows
    only the `playbooks` read finds every next call in what the answer before
    it says."""

    def setUp(self):
        at_the_door(self)
        self.supply = Supply(self, manifest(), manifest(id=LOGS, effect="read", retry="safe"))
        self.person = web_principal(operator())

    def found(self, door, effect):
        """What a caller learns before it asks: the resources HQ has, a playbook
        of ``effect`` from the `playbooks` read, and its command."""

        resources = {each["name"] for each in door("describe_resources")["resources"]}
        listed = door("list_resource", name="playbooks")["items"]
        row = next(each for each in listed if (each["effect"] == "read") == (effect == "read"))
        playbook = door("get_resource", name="playbooks", identifier=row["playbook"])
        (command,) = door("describe_capabilities", name=playbook["capability"])["capabilities"]
        return resources, playbook, command

    def test_a_held_change_is_followed_from_what_each_answer_says(self):
        for door in each_door(self, ASKER, *FOLLOWS, doors=UNDOCUMENTED):
            with door:
                resources, playbook, command = self.found(door, "infrastructure_change")
                payload = {"hosts": playbook["reachable"], "parameters": {"service": "web"}, "idempotency_key": "k"}

                held = door.capability(command["name"], payload)
                self.assertEqual(held.get("status"), "awaiting_approval", held)
                holds, held_id = _named(held["message"], resources), held["approval"]["id"]
                waiting = door("get_resource", name=holds, identifier=held_id)
                self.assertEqual((waiting["state"], waiting.get("done", False)), ("pending", False))
                pressed(APPROVE, approval_id=held_id, principal=self.person)
                _work(TASK)

                settled = door("get_resource", name=holds, identifier=held_id)
                self.assertTrue(settled["done"])
                runs = _named(" ".join(command["execution_notes"]), resources)
                run = door("get_resource", name=runs, identifier=settled["operation"])
                task = {**TASK, "ran_for": "", "tone": "good"}
                self.assertEqual((run["playbook"], run["state"], run["events"]), (RESTART, "succeeded", [task]))
                # What the worker reported beside its tasks says none of them again.
                self.assertEqual(set(run["result"]), {"outcome"})

    def test_a_caller_that_only_reads_runs_a_read_unheld_from_what_each_answer_says(self):
        # The worker reaches one machine, which the read offers as the one to name.
        self.supply.reach((DB, "read"))
        for door in each_door(self, READER, *FOLLOWS, doors=UNDOCUMENTED):
            with door:
                resources, playbook, command = self.found(door, "read")
                self.assertEqual((playbook["playbook"], playbook["reachable"]), (LOGS, [DB]))

                asked = door.capability(command["name"], {"hosts": [DB], "parameters": {"service": "web"}})
                self.assertTrue(asked.get("queued"), asked)
                self.assertFalse(ApprovalRequest.objects.exists())
                runs = _named(" ".join(command["execution_notes"]), resources)
                run_id = asked["operation"]["id"]
                self.assertEqual(door("get_resource", name=runs, identifier=run_id)["state"], "queued")
                _work({**TASK, "host": DB, "outcome": "ok", "task": "Read the journal"})

                run = door("get_resource", name=runs, identifier=run_id)
                self.assertEqual((run["playbook"], run["state"], run["hosts"]), (LOGS, "succeeded", [DB]))
                self.assertEqual(run.get("approved_by", ""), "")


class ApprovedTests(TestCase):
    def setUp(self):
        at_the_door(self)
        self.browser = RequestFactory().post("/")
        self.browser.user = operator()
        self.person = web_principal(self.browser.user)
        CapabilityRule.objects.create(subject=WRITER.client, capability="project.create", rule="approve")

    def test_a_change_an_operator_holds_is_one_request_until_it_is_approved_then_answers_as_it_ran(self):
        for door in each_door(self, WRITER):
            with door:
                first, again = (
                    door.capability("project.create", PROJECT | {"idempotency_key": "example-held"}) for _ in range(2)
                )
                self.assertEqual([each.get("status") for each in (first, again)], ["awaiting_approval"] * 2)
                self.assertEqual(again["approval"]["id"], first["approval"]["id"])
                self.assertTrue(again["repeated"])
                self.assertFalse(Project.objects.exists())

                before = audit_rows.mark()
                with request_context.bind(self.browser):
                    pressed(APPROVE, approval_id=first["approval"]["id"], principal=self.person)
                # The approver's session is no part of who did it: the agent signed in as itself.
                rows = audit_rows.since(before).filter(metadata__actor=WRITER.client)
                self.assertEqual({row.user for row in rows}, {None})
                ran = door.capability("project.create", PROJECT | {"idempotency_key": "example-held"})

                self.assertEqual(ran["project"]["slug"], "once", ran)
                self.assertEqual(Project.objects.count(), 1)


@GROUPS_GIVE_ROLES
@override_settings(SEVERINO_OIDC_ENABLED=True)
class PasskeyTests(TestCase):
    """A command that needs a passkey runs for a person who used theirs, whichever door asked."""

    def setUp(self):
        at_the_door(self)
        self.enterContext(commands_registered(replace(command_spec("project.create"), passkey=lambda *_: True)))
        self.user = operator()
        self.person = web_principal(self.user)

    def test_an_agents_call_waits_and_its_approver_is_the_one_asked(self):
        # The rule that lets an agent past an approval does not let it past this one.
        CapabilityRule.objects.create(subject=WRITER.client, capability="project.create", rule="allow")
        for door in each_door(self, WRITER):
            with door:
                payload = PROJECT | {"idempotency_key": "example-held"}
                held = door.capability("project.create", payload)
                self.assertEqual(held.get("status"), "awaiting_approval", held)
                approval = held["approval"]["id"]

                asked = pressed(APPROVE, approval_id=approval, principal=self.person)
                self.assertEqual(asked["error"]["code"], "insufficient_user_authentication", asked)
                self.assertFalse(Project.objects.exists())

                # The same request still waits, for the same press with the passkey used.
                proven = replace(self.person, passkey_at=int(time.time()))
                answer = pressed(APPROVE, approval_id=approval, principal=proven)
                self.assertTrue(answer["ok"], answer)
                self.assertEqual(door.capability("project.create", payload)["project"]["slug"], "once")
                self.assertEqual(Project.objects.count(), 1)

    def test_no_other_door_can_answer_for_the_passkey(self):
        bind_sign_in(self.user, sign_in_subject(ISSUER, PERSON))
        phone = Caller("example-phone", f"{WRITER.scope} own_device", {"sub": PERSON, **resolving()})
        for caller, doors in ((phone, (API, MCP)), (OPERATOR, (SHELL, SDK))):
            for door in each_door(self, caller, doors=doors):
                with door:
                    refused = door.capability("project.create", PROJECT | {"idempotency_key": "a"})
                    self.assertEqual(refused["error"]["code"], "insufficient_user_authentication", refused)
                    self.assertFalse(Project.objects.exists())


def _denied(since):
    """Who each denied row written since ``since`` names, by the interface it came through."""

    rows = audit_rows.since(since).filter(action=AuditLog.Action.DENIED)
    return [(row.metadata["interface"], row.metadata["actor"], row.metadata["reason"]) for row in rows]


@GROUPS_GIVE_ROLES
class StoppedTests(TestCase):
    """What stops an agent stops it at both agent doors in the protocol's own
    answer, runs nothing and is recorded by its name. MCP's client would drop a
    server that refused its connection, so its listing is still served."""

    def setUp(self):
        at_the_door(self)
        # Limits of each test's own on a clock that stands still, so a second
        # call is inside the first's minute on any runner.
        self.limits = agent_limits.Limits(lambda: 1000.0)
        self.enterContext(patch.object(agent_limits, "_LIMITS", self.limits))

    def test_the_pause_stops_an_agent_until_it_is_lifted_and_never_a_persons_device(self):
        bind_sign_in(operator(), sign_in_subject(ISSUER, PERSON))
        phone = Caller("example-phone", f"{WRITER.scope} own_device", {"sub": PERSON, **resolving()})
        for door in each_door(self, WRITER, doors=(API, MCP)):
            with door:
                AgentAccess.objects.update_or_create(pk=1, defaults={"paused": True})
                before = audit_rows.mark()

                stopped = door.capability("project.create", PROJECT | {"idempotency_key": "a"})
                self.assertEqual(stopped["error"]["code"], "agents_paused", stopped)
                self.assertFalse(Project.objects.exists())
                self.assertEqual(_denied(before), [(door.name, WRITER.client, "agents_paused")])

                theirs = door.as_(phone).capability(
                    "project.create", PROJECT | {"slug": "from-the-phone", "idempotency_key": "b"}
                )
                self.assertTrue(theirs["ok"], theirs)

                AgentAccess.objects.update(paused=False)
                resumed = door.capability("project.create", PROJECT | {"idempotency_key": "a"})
                self.assertTrue(resumed["ok"], resumed)

    @override_settings(SEVERINO_AGENT_CALLS_PER_MINUTE=1, SEVERINO_AGENT_CALL_BURST=4)
    def test_an_agent_past_its_rate_is_told_to_wait_and_a_flood_is_recorded_once(self):
        for door in each_door(self, READER, "describe_connections", doors=(API, MCP)):
            with door, patch.object(agent_limits, "_LIMITS", agent_limits.Limits(lambda: 1000.0)):
                before = audit_rows.mark()
                answers = [door("describe_connections") for _ in range(8)]

                codes = [answer.get("error", {}).get("code") for answer in answers]
                self.assertIsNone(codes[0], answers[0])
                self.assertEqual(set(codes[4:]), {"rate_limited"})
                self.assertEqual(_denied(before), [(door.name, READER.client, "rate_limited")])
        refused = [Client().get("/api/v2/", headers=READER.bearer()) for _ in range(5)][-1]
        self.assertEqual(refused.status_code, 429)
        self.assertGreaterEqual(int(refused["Retry-After"]), 1)

    @override_settings(SEVERINO_AGENT_CALLS_AT_ONCE=1)
    def test_what_a_client_did_for_one_person_is_counted_on_no_other_persons_row(self):
        callers = {sign_in_subject(ISSUER, sub): replace(WRITER, claims={"sub": sub, **resolving()}) for sub in "ab"}
        for name, key in enumerate(callers):
            bind_sign_in(person(username=f"example-{name}"), key)
        for door in each_door(self, WRITER, doors=(API, MCP)):
            with door:
                for key, caller in {"": WRITER, **callers}.items():
                    its = door.as_(caller)
                    made = its.capability(
                        "project.create", PROJECT | {"slug": f"by-{key}"[:20], "idempotency_key": "a"}
                    )
                    self.assertTrue(made["ok"], made)
                    with self.limits.occupy(subject_of(WRITER.client, key)):
                        its.capability("project.create", PROJECT | {"idempotency_key": "b"})

                rows = agent_activity.standings()
                self.assertEqual({each.identity.person_key for each in rows}, {"", *callers})
                for each in rows:
                    did = each.activity
                    self.assertEqual({entry.user for entry in did.latest}, {each.identity.person})
                    self.assertEqual((did.refused, did.limited, did.changes), (1, 1, len(did.latest) - 1))

    @override_settings(SEVERINO_AGENT_CALLS_AT_ONCE=1, SEVERINO_AGENT_CALLS_AT_ONCE_OVERALL=2)
    def test_a_call_past_the_agents_calls_at_once_or_everyones_runs_nothing(self):
        for busy in ((WRITER.client,), ("example-a", "example-b")):
            for door in each_door(self, WRITER, doors=(API, MCP)):
                with door, ExitStack() as held:
                    for client in busy:
                        held.enter_context(self.limits.occupy(client))

                    answer = door.capability("project.create", PROJECT | {"idempotency_key": "a"})

                    self.assertEqual(answer["error"]["code"], "too_many_calls", answer)
                    self.assertFalse(Project.objects.exists())


@GROUPS_GIVE_ROLES
class ScopeTests(TestCase):
    """A call the token's grant alone refuses names the permission to grant its
    client on HQ's Agents page. What granting cannot fix names nothing to grant."""

    def setUp(self):
        at_the_door(self)
        bind_sign_in(person(), sign_in_subject(ISSUER, PERSON))

    def _persons(self, scope, role=Role.OPERATOR):
        return Caller(WRITER.client, scope, {"sub": PERSON, **resolving(role)})

    def test_what_a_grant_would_open_is_named_to_grant(self):
        create = {"name": "project.create", "payload": PROJECT | {"idempotency_key": "a"}}
        for caller, tool, arguments, scope in (
            (READER, "execute_capability", create, "write_projects"),
            (self._persons("read"), "execute_capability", create, "write_projects"),
            (self._persons("read own_device"), "execute_capability", create, "write_projects"),
            (Caller("example-agent", "write_projects"), "list_resource", {"name": "projects"}, "read"),
        ):
            for door in each_door(self, caller, tool):
                with door:
                    error = door(tool, **arguments)["error"]

                    self.assertEqual((error["code"], error["details"]["scope"]), ("insufficient_scope", scope))
                    self.assertTrue(error["details"]["grant_url"].endswith("/agents/#agents"), error)
                    self.assertIn("HQ's Agents page", error["message"])
                    self.assertNotIn("Pocket ID", error["message"])

    def test_what_a_grant_cannot_open_names_nothing_to_grant(self):
        scope = "read write_projects govern_agents"
        denied = {"subject": subject_of(WRITER.client, sign_in_subject(ISSUER, PERSON)), "rule": "deny"}
        for case, role, name, payload, code in (
            ("the person's role lacks it", Role.VIEWER, "project.create", PROJECT, "forbidden"),
            ("held only by a person", Role.OPERATOR, "agent.access.set", {"paused": True}, "forbidden"),
            ("an operator's rule", Role.OPERATOR, "project.create", PROJECT, "denied_by_policy"),
        ):
            for door in each_door(self, self._persons(scope, role)):
                with self.subTest(case), door:
                    if code == "denied_by_policy":
                        CapabilityRule.objects.create(capability=name, **denied)

                    error = door.capability(name, payload | {"idempotency_key": "a"})["error"]

                    self.assertEqual((error["code"], "details" in error), (code, False), error)


KEEP, IMPORT = "example.file.upload", "example.document.import"
DOCUMENT = Upload(max_bytes=1024 * 1024)


@dataclass(frozen=True, slots=True)
class ExampleKeep:
    file: Annotated[ReceiptFile, Upload(max_bytes=MAX_RECEIPT_BYTES)]


@dataclass(frozen=True, slots=True)
class ExampleDocument:
    name: RequiredText
    content: str


@dataclass(frozen=True, slots=True)
class ExampleImport:
    """Shaped as an extension's import is: a list of documents, each a file."""

    documents: Annotated[list[Annotated[ExampleDocument, DOCUMENT]], NonEmpty(), Field(max_length=2)]


def _kept(command: ExampleKeep | ExampleImport, *, principal) -> dict:
    return {"ok": True}


def _file(size):
    content = base64.b64encode(b"\0" * size).decode("ascii")
    return {"file": {"name": "scan.pdf", "content_type": "application/pdf", "content": content}}


class FileTests(TestCase):
    """A file sent as base64 is held to its own declared limit, never to one body limit for every call."""

    def setUp(self):
        at_the_door(self)
        specs = tuple(
            CapabilitySpec(name, "Keep example files.", "remote_write", "write_projects", command, _kept)
            for name, command in ((KEEP, ExampleKeep), (IMPORT, ExampleImport))
        )
        graph = compile_integration_graph(capabilities=specs, resources=(), connections=())
        self.enterContext(override_integration_graph(graph))

    def test_a_file_is_held_to_its_fields_limit_and_a_body_past_every_file_is_refused_unread(self):
        said = set()
        for door in each_door(self, WRITER, doors=UNDOCUMENTED):
            with door:
                within = door.capability(KEEP, _file(MAX_RECEIPT_BYTES) | {"idempotency_key": "a"})
                over = door.capability(KEEP, _file(MAX_RECEIPT_BYTES + 1) | {"idempotency_key": "b"})

                self.assertTrue(within["ok"], str(within)[:500])
                self.assertEqual(over["error"]["code"], "invalid_input")
                said.add(over["error"]["message"])
        self.assertEqual(len(said), 1, said)

        with patch.object(base64, "b64decode") as decode:
            self.assertFalse(door.capability(KEEP, _file(MAX_RECEIPT_BYTES + 3) | {"idempotency_key": "d"})["ok"])
        decode.assert_not_called()

        past = _file(MAX_RECEIPT_BYTES * 2)
        api = Client().post(
            f"/api/v2/capabilities/{KEEP}/",
            json.dumps({"payload": past}),
            content_type="application/json",
            headers=WRITER.bearer() | {"Idempotency-Key": "c"},
        )
        self.assertEqual((api.status_code, api.json()["error"]["code"]), (413, "request_too_large"))
        call = rpc("tools/call", name="execute_capability", arguments={"name": KEEP, "payload": past})
        self.assertEqual(async_to_sync(posting)(lambda post: post(WRITER, call)).status_code, 413)

    def test_each_file_of_a_list_is_held_to_its_own_limit(self):
        full = DOCUMENT.max_encoded
        for door in each_door(self, WRITER, doors=UNDOCUMENTED):
            with door:
                within, over = (
                    door.capability(IMPORT, {"documents": files, "idempotency_key": f"example-{len(files)}"})
                    for files in (
                        [{"name": "a.csv", "content": "A" * full}],
                        [{"name": "a.csv", "content": "A" * (full + past)} for past in range(2)],
                    )
                )
                self.assertTrue(within["ok"], str(within)[:500])
                self.assertEqual(over["error"]["details"][0]["loc"], ["documents", 1], str(over)[:500])


class WithheldTests(TestCase):
    """What no read says at any door: a credential a controller reported, and a family's state its caller may not read."""

    def setUp(self):
        at_the_door(self)

    def test_no_read_answers_with_a_credential_a_controller_reported(self):
        self.enterContext(host_only())
        sentinel.plant_credentials()
        granted(READER.client, "read")
        for caller in (READER, OPERATOR):
            for door in each_door(self, caller, "list_resource"):
                with door:
                    kinds = [
                        kind["name"]
                        for kind in door("describe_resources")["resources"]
                        if kind.get("permitted") and kind["operations"].get("list")
                    ]
                    reading = {"name": "readings", "identifier": sentinel.READING}
                    whole = door("get_resource", **reading)
                    answers = [
                        whole,
                        # A mask names every key the record has, so nothing can come from outside the redacted one.
                        door("get_resource", **reading, fields=[key for key in whole if key != "ok"]),
                        door("get_resource", name="records", identifier="sentinel-rewrite"),
                        door("describe_connections"),
                        door("get_findings"),
                        door("get_topology", focus=f"resource:{sentinel.RESOURCE}", depth=5),
                        *(door("list_resource", name=kind) for kind in kinds),
                    ]
                    self.assertEqual([answer for answer in answers if answer.get("ok") is False], [])

                    said = json.dumps(answers, default=str)
                    self.assertNotIn(sentinel.SENTINEL, said)
                    # What was planted was served: the absence is not vacuous.
                    self.assertIn(sentinel.CONNECTION, said)
                    self.assertIn(sentinel.REWRITE, said)

    @override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
    def test_no_read_of_a_held_request_answers_with_a_value_its_command_only_takes(self):
        address = f"https://calendar.example.com/{sentinel.SENTINEL}.ics"
        CapabilityRule.objects.create(subject=SUBSCRIBER.client, capability=ADD, rule="approve")
        sent = {"name": "Example", "address": address, "idempotency_key": "example-feed"}
        for door in each_door(self, SUBSCRIBER, "execute_capability", "get_resource"):
            with door:
                held = door.capability(ADD, sent)["approval"]
                read = door("get_resource", name="approvals", identifier=held["id"])
                self.assertNotIn(sentinel.SENTINEL, json.dumps(read))
                withheld = [row["label"] for row in read["change"]["rows"] if row.get("redacted")]
                self.assertEqual(withheld, ["Feed address"])

    def test_no_read_names_a_doc_past_its_readers_level(self):
        levels = DocumentationRecord.Sensitivity
        project = Project.objects.create(name="Example", slug="example")
        for level in (*levels.values, "gone"):
            doc = DocumentationRecord.objects.create(
                doc_id=f"rb-{level}",
                title=f"Quillwort {level}",
                sensitivity=levels.RESTRICTED if level == "gone" else level,
            )
            doc.related_projects.add(project)
            doc.title = f"Bracken {level}"
            doc.save()
        doc.delete()
        withheld = (levels.SENSITIVE, levels.RESTRICTED, "gone")
        whole = list_resource("audit", {"limit": 100}, principal=web_principal(operator()))["items"]
        self.assertIn("rb-restricted", str(whole))
        for door in each_door(self, AUDITOR, "list_resource"):
            with door:
                rows = door("list_resource", name="audit", limit=100)["items"]
                docs = door("list_resource", name="documentation")
                by_message = door("list_resource", name="audit", filters={"sort": "message"})["items"]
                answers = [
                    rows,
                    docs,
                    by_message,
                    *(door("get_resource", name="audit", identifier=row["id"]) for row in rows),
                    door("list_resource", name="audit", filters={"events": True}),
                    *(
                        door("list_resource", name=name, filters={"query": text})
                        for name in ("audit", "search")
                        for text in ("Quillwort", "Bracken", "rb")
                    ),
                    door("get_resource", name="projects", identifier="example"),
                    [str(moment.title) for moment in near(timezone.now(), limit=50)],
                ]
                self.assertFalse([answer for answer in answers if "error" in answer])
                said = json.dumps(answers)
                for level in withheld:
                    for word in (f"rb-{level}", f"Quillwort {level}", f"Bracken {level}"):
                        self.assertNotIn(word, said)
                self.assertIn("rb-internal", said)
                # The log has no gap, and nothing a withheld row says decides where an order puts it.
                self.assertLessEqual({row["id"] for row in whole}, {row["id"] for row in rows})
                self.assertFalse(any(row.get("message") for row in by_message[: len(withheld)]))
                self.assertEqual((docs["total"], sum(docs["totals"]["by_status"].values())), (2, 2))

    def test_how_a_connection_family_past_the_callers_grant_stands_is_said_nowhere(self):
        held = ConnectionInstance("example-held", "Example held", "example", "good", "healthy", credential_model="none")
        family = ConnectionSpec(
            "example.infrastructure", "Example authority", "An example.", "manage_infrastructure", lambda: (held,)
        )
        with offering(family, alone=True):
            for door in each_door(self, READER, "list_resource"):
                with door:
                    described = door("describe_connections")
                    (theirs,) = (each for each in described["connections"] if each["name"] == family.name)
                    self.assertFalse(theirs.get("permitted"))
                    for answer in (described, door("list_resource", name="connections"), door("get_topology")):
                        self.assertNotIn("error", answer)
                        self.assertNotIn(held.id, json.dumps(answer))
            whole = At(self, SHELL, OPERATOR)("list_resource", name="connections")
            self.assertIn(held.id, json.dumps(whole))

    @GROUPS_GIVE_ROLES
    def test_one_persons_rule_changes_nothing_another_person_on_the_same_client_is_offered(self):
        managing_everything()
        declare("example-rewrite", "adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.10"})
        command = "infrastructure.resource.update"
        people = []
        for sub in (PERSON, "example-other"):
            bind_sign_in(person(username=sub), sign_in_subject(ISSUER, sub))
            people.append(Caller(ASKER.client, ASKER.scope, {"sub": sub, **resolving()}))
        ruled, other = people
        blocked = subject_of(ruled.client, sign_in_subject(ISSUER, PERSON))
        CapabilityRule.objects.create(subject=blocked, capability=command, rule=CapabilityRule.Rule.DENY)
        for door in each_door(self, ruled, "get_topology"):
            for reader, offered in ((ruled, False), (other, True)):
                with self.subTest(offered=offered):
                    answer = door.as_(reader)("get_topology", focus="resource:example-rewrite")
                    self.assertNotIn("error", answer)
                    self.assertEqual(command in json.dumps(answer), offered)

    @override_settings(SEVERINO_SITE_HOST="hq.example.com", SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
    def test_only_a_person_changes_where_hqs_own_names_go(self):
        site_server()
        update, create = "infrastructure.resource.update", "infrastructure.resource.create"
        remove = "infrastructure.resource.remove"
        sign_in = host_of(settings.OIDC_ISSUER)
        record = {"zone": "example.com", "record_type": "A", "content": "192.0.2.10", "ttl": 300, "proxied": False}
        ours = record | {"name": "hq.example.com"}
        theirs = record | {"name": "app.example.com"}
        declare("example-hq", "cloudflare.dns_record", ours)
        declare("example-sign-in", "adguard.rewrite", {"domain": sign_in, "answer": "192.0.2.10"})
        declare("example-app", "cloudflare.dns_record", theirs)
        moved = {"domain": sign_in, "answer": "198.51.100.10"}
        wildcard = f"*.{sign_in.partition('.')[2]}"
        refused = (
            *(
                (update, "example-hq", {"spec": ours | changed})
                for changed in (
                    {"content": "198.51.100.10"},
                    {"record_type": "CNAME", "content": "elsewhere.example.net"},
                    {"name": "app2.example.com"},
                    {"proxied": True, "ttl": 1},
                )
            ),
            (update, "example-hq", {"enabled": False}),
            (remove, "example-hq", {}),
            (remove, "example-sign-in", {}),
            (update, "example-sign-in", {"spec": moved}),
            (update, "example-app", {"spec": theirs | {"name": "HQ.example.com.", "content": "198.51.100.10"}}),
            (create, None, {"key": "c", "kind": "adguard.rewrite", "spec": moved | {"domain": wildcard}}),
            ("service.publish", None, {"hostname": "hq.example.com", "server": EDGE, "upstream": "9000"}),
            ("service.publish", None, {"hostname": sign_in, "server": EDGE, "upstream": "9000"}),
        )
        allowed = (
            (update, "example-hq", {"spec": ours | {"ttl": 600}}),
            (update, "example-app", {"spec": theirs | {"content": "198.51.100.10"}}),
            (remove, "example-app", {}),
        )
        for asker in (ASKER, OPERATOR):
            for place, door in enumerate(each_door(self, asker)):
                # Each case once for its asker, then one refused at every other door.
                cases = refused[:1] if place else (*refused, *allowed)
                with door:
                    for number, (name, target, sent) in enumerate(cases):
                        carried = {"target": target} if target else {}
                        with self.subTest(name=name, target=target, sent=sent):
                            answer = door.capability(name, {**sent, "idempotency_key": f"example-{number}"}, **carried)
                            if number < len(refused):
                                self.assertIn("signed-in person", answer["error"]["message"])
                            else:
                                self.assertTrue(answer["ok"], answer)
        someone = web_principal(operator())
        ran = run_capability(
            update,
            {"spec": ours | {"content": "198.51.100.10"}},
            principal=someone,
            target="example-hq",
            idempotency_key="person",
        )
        self.assertTrue(ran.answer["ok"])

    def test_kind_and_kinds_sent_together_each_narrow_the_list(self):
        declare("example-machine", "machine", {"name": "example"})
        declare("example-network", "network")
        for door in each_door(self, READER, "list_resource"):
            for kind, kept in (("machine", ["example-machine"]), ("caddy.route", [])):
                with door:
                    both = {"kind": kind, "kinds": "machine,network"}
                    listed = door("list_resource", name="records", filters=both)
                    self.assertNotIn("error", listed)
                    self.assertEqual([each["key"] for each in listed.get("items", [])], kept)
