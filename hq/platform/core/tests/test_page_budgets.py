"""What a page costs over the bench estate: the same at any size, and nothing derived twice."""

from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import timedelta
from functools import partial
from http import HTTPStatus
from itertools import count
from typing import Any
from uuid import UUID

from django.db import connection
from django.db.models import QuerySet
from django.test import Client, TestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.analytics.models import RumDaily
from hq.domains.control_plane.models import (
    InboundEvent,
    InboundFact,
    InboundOutcome,
    InboundSource,
    OperationRequest,
    ProviderConnection,
    WorkflowInstance,
)
from hq.domains.jobs.models import Job
from hq.platform.application import inbound_testing, readings
from hq.platform.application.cadence import ask
from hq.platform.application.derivation_testing import frozen, uncached
from hq.platform.application.derivations import counting, forget
from hq.platform.application.findings import rules, rules_testing
from hq.platform.application.github_estate import repositories
from hq.platform.application.host_work import prune_audit
from hq.platform.application.instance_rows import Carried, Move
from hq.platform.application.instances import file_in
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.resources import get_resource, list_resource, resource_registry
from hq.platform.application.security import CONTROLLER_INTERFACE, cli_principal, web_principal
from hq.platform.application.sequence_reads import list_instances
from hq.platform.application.sequence_steps import Flow
from hq.platform.application.tests.host_only import host_only
from hq.platform.core import page_costs, seeds
from hq.platform.core.bench import Seeded, seed
from hq.platform.core.bench_requests import pages
from hq.platform.core.bindings import audit_operation
from hq.platform.core.database import optimize
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog, ServerError

from .estate_sizes import SMALL, assert_cost_does_not_grow, at_both_sizes, long_ago, steps_by

# What only accrues, as it stands once it is done with, and how much of each is laid behind the
# estate: enough that reading one whole, a step a row at the least, is told from what a page moves.
HISTORY_ROWS = 2000
HISTORY: tuple[tuple[Callable[[], QuerySet], Callable[[Any, str], dict[str, Any]]], ...] = (
    (InboundEvent.objects.all, lambda _row, name: {"delivery_id": name}),
    # What events told of the estate's repositories, whose records name no moment they were read.
    (
        InboundFact.objects.all,
        lambda row, name: {
            "inbound_event": InboundEvent.objects.create(
                provider=row.provider,
                event=row.event,
                delivery_id=name,
                source=InboundSource.WORKER,
                outcome=InboundOutcome.APPLIED,
                received_at=row.said_at,
                applied_at=row.said_at,
            )
        },
    ),
    (
        AuditLog.objects.all,
        lambda row, name: {
            "object_id": name,
            "connection": ProviderConnection.objects.values_list("connection_ref", flat=True)[0],
            "metadata": {**row.metadata, "trace": name},
        },
    ),
    (RumDaily.objects.all, lambda _row, _name: {}),
    (WorkflowInstance.objects.exclude(ended_at=None).all, lambda _row, name: {"pk": UUID(name), "key": name}),
    (Job.objects.exclude(finished_at=None).all, lambda _row, name: {"pk": UUID(name)}),
    (
        OperationRequest.objects.exclude(completed_at=None).all,
        lambda row, name: {
            "pk": UUID(name),
            "idempotency_key": name,
            "claimed_at": row.completed_at,
            "instance": None,
            "approval": None,
        },
    ),
)


class _Numbered(RuntimeError):
    """A check's error whose words differ each time it is raised, as one naming an id or a time does."""

    raised = count()

    def __str__(self) -> str:
        return f"An example check raised, as call {next(self.raised)}."


# The pages whose cost is held once their derivations are stored; every listed one is held to no repeat.
STORED_PAGES = (
    "notification_count",
    "dashboard",
    "notifications",
    "control_plane:findings",
    "control_plane:topology",
    "control_plane:list",
    "control_plane:tailnet",
    "control_plane:machine",
    "control_plane:detail",
    "jobs:list",
    "command:run",
    "control_plane:services",
    "control_plane:service",
    "control_plane:connections",
    "control_plane:events",
    "control_plane:containers",
    "control_plane:machines",
    "hq_self",
    "releases:list",
    "zones:detail",
    "calendar:month",
    "search?q=example",
)
# What a page's notifications are derived from, each costly over a real estate.
ESTATE_CHAIN = (
    "infrastructure.services",
    "infrastructure.topology",
    "infrastructure.findings",
    "notifications.raised",
    "dashboard.sections",
)


def _twice(url: str, sent: list[Counter[str]]) -> dict[str, list[str]]:
    """Each statement one request of a visit to ``url`` sent twice, by its address."""

    twice = sorted(sql for each in sent for sql in page_costs.repeats(each))
    return {url: twice} if twice else {}


def _repeated(client: Client, urls: list[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for url in urls:
        answer, sent = page_costs.visits(client, url)
        assert answer.status_code == HTTPStatus.OK, url
        found |= _twice(url, sent)
    return found


def _read_costs(seeded: Seeded) -> dict[str, int]:
    """The queries each resource's list and a read of its first record send, every answer derived in the count."""

    reader, registry, costs = web_principal(seeded.user), resource_registry(), {}
    hostname = seeded.resource.spec["domain"]
    named = {"service.paths": hostname, "relationships": f"service:{hostname}"}
    with uncached():
        for name in [name for name, spec in registry.items() if spec.listing]:
            query = {"query": "example"} if name == "search" else {}
            with CaptureQueriesContext(connection) as sent:
                items = list_resource(name, query, principal=reader, fields=["*"])["items"]
            costs[f"list {name}"] = len(sent)
            if items and (identifier := registry[name].identifier) in items[0]:
                named[name] = items[0][identifier]
        for name in [name for name in named if registry[name].detail]:
            # A held request is its asker's alone, and a refusal is a read as well.
            with CaptureQueriesContext(connection) as sent, suppress(RecordNotFound):
                get_resource(name, named[name], principal=reader)
            costs[f"get {name}"] = len(sent)
    return costs


# Public DNS changes on, so the domain page draws every control its records offer.
@tag("walk")
@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class StoredPageBudgetTests(TestCase):
    """What a reader pays for a page, its whole response, is the same at any
    size, on the visit that derives and between two changes of the estate,
    where it derives nothing.

    The estate adopts the example procedures, so it holds automation runs in
    every state at both sizes, which Jobs, the machine's page and the
    procedure's command list.
    """

    # A failure names every statement sent twice.
    maxDiff = None

    def _costs(
        self, seeded: Seeded
    ) -> tuple[dict[str, int], dict[str, tuple[int, int]], Counter, Counter, dict, tuple[dict, dict], dict[str, int]]:
        # Each size starts as a process that has served no page.
        forget()
        self.client.force_login(seeded.user)
        named = pages(seeded)
        urls = {name: named[name] for name in STORED_PAGES}
        with host_only(), frozen():
            deriving, found, repeated, again = {}, {}, {}, Counter()
            with counting() as (first, _served):
                for name, url in urls.items():
                    answer, sent = page_costs.visits(self.client, url)
                    self.assertEqual(answer.status_code, 200, name)
                    deriving[name] = page_costs.queries(*sent)
            for name, url in urls.items():
                with counting() as (ran, served):
                    sent = page_costs.visits(self.client, url)[1]
                again.update(ran)
                found[name] = (page_costs.queries(*sent), sum(served.values()))
                repeated |= _twice(url, sent)
            # Once more, each now reading in one query what its last visit read, then with a
            # read asked of every connection, and of each, that no pass has answered yet.
            settled = {name: page_costs.queries(*page_costs.visits(self.client, url)[1]) for name, url in urls.items()}
            for ref in ProviderConnection.objects.values_list("connection_ref", flat=True).distinct():
                ask(connections=(ref,))
            ask(every=True)
            pending = {name: page_costs.cost(self.client, url)["queries"] for name, url in urls.items()}
            reads = _read_costs(seeded)
        return deriving, found, Counter(first), again, repeated, (pending, settled), reads

    def test_a_page_costs_the_same_at_any_size_asks_each_query_once_and_a_second_visit_derives_nothing(self):
        small, large = at_both_sizes(self._costs)
        (small_deriving, small_stored, small_first, small_again, small_twice, small_pending, small_reads) = small
        (large_deriving, large_stored, large_first, large_again, large_twice, large_pending, large_reads) = large

        self.assertEqual(large_deriving, small_deriving)
        self.assertEqual(large_stored, small_stored)
        self.assertEqual(large_first, small_first)
        # A list past one page counts its rows, which a shorter one need not.
        grown = {name: (small_reads[name], cost) for name, cost in large_reads.items() if cost > small_reads[name] + 1}
        self.assertEqual(grown, {})
        self.assertEqual(max(large_first.values()), 1, "readers who hold the same share each answer")
        self.assertEqual((small_again, large_again), (Counter(), Counter()))
        self.assertEqual((small_twice, large_twice), ({}, {}))
        # A read waiting on the controller changes what a page's controls say, never what it costs.
        self.assertEqual(small_pending[0], small_pending[1])
        self.assertEqual(large_pending[0], large_pending[1])
        # Every other listed page, over the large estate still held, once each has been visited.
        with host_only(), frozen():
            for url in page_costs.listed_pages():
                page_costs.visits(self.client, url)
            self.assertEqual(_repeated(self.client, page_costs.listed_pages()), {})


@tag("walk")
class DerivedOnceTests(TestCase):
    """What changes nothing the estate is derived from derives none of it again."""

    # A failure names every statement that grew.
    maxDiff = None

    @classmethod
    def setUpTestData(cls):
        cls.seeded = seed(SMALL)

    def setUp(self):
        forget()
        self.client.force_login(self.seeded.user)

    def test_what_ended_long_ago_costs_a_page_or_an_agents_read_nothing(self):
        with host_only():
            reads: dict[str, Callable[[], object]] = {
                url: partial(self.client.get, url, secure=True) for url in page_costs.listed_pages()
            }
            reads |= {
                name: partial(list_resource, name, principal=web_principal(self.seeded.user))
                for name, spec in resource_registry().items()
                if spec.listing is not None
            }
            for number in range(20):
                inbound_testing.told(next(iter(repositories())), "workflow_job.completed", f"{number:040x}")
        # A page of workflows, jobs and runs is full before and after, so what grows is what reads past it.
        for kept, anew in HISTORY[-3:]:
            long_ago(kept(), HISTORY_ROWS, anew)
        optimize()
        with host_only(), frozen():
            for read in reads.values():
                read()
            before = {name: steps_by(read) for name, read in reads.items()}
            for kept, anew in HISTORY:
                long_ago(kept(), HISTORY_ROWS, anew)
            with audit_operation(operation="audit.prune", principal=cli_principal()):
                prune_audit()
            grown = {
                (name, sql): taken - before[name][sql]
                for name, read in reads.items()
                for sql, taken in steps_by(read).items()
                if taken - before[name][sql] > HISTORY_ROWS
            }
        self.assertEqual(grown, {})

    def test_a_heartbeat_a_read_asked_or_a_sign_in_leaves_the_estate_derived_as_it_was(self):
        urls = pages(self.seeded)
        with host_only(), frozen() as clock:
            # A controller that reports, as it does every minute.
            readings.record(readings.heartbeat("controller"), {})
            for name in ("dashboard", "notifications"):
                self.client.get(urls[name])
            clock.shift(timedelta(seconds=1))
            readings.record(readings.heartbeat("controller"), {})
            # The same person signing in again, which moves when they last did.
            self.client.force_login(self.seeded.user)
            ask(every=True)
            with counting() as (ran, _served):
                for name in ("dashboard", "notifications"):
                    self.assertEqual(self.client.get(urls[name]).status_code, 200, name)

        self.assertEqual(sorted(name for name in ESTATE_CHAIN if ran[name]), [])

    # A check that raises is logged, not raised, as on a served page.
    @override_settings(SEVERINO_STRICT_PRINT=False)
    def test_a_check_that_raises_is_kept_once_and_leaves_the_estate_derived(self):
        urls = pages(self.seeded)
        error = _Numbered()
        readers = ("control_plane:findings", "dashboard", "notifications")
        with host_only(), frozen(), rules_testing.raising(rules.RULES[0], error):
            # The visits that keep the error, then derive each reader's
            # findings once more past the write that kept it.
            for _ in range(2):
                for name in readers:
                    self.client.get(urls[name])
            with counting() as (ran, _served):
                for name in readers:
                    self.assertEqual(self.client.get(urls[name]).status_code, 200, name)

        self.assertEqual(ServerError.objects.filter(exception=f"{__name__}._Numbered").count(), 1)
        self.assertEqual(sorted(name for name in ESTATE_CHAIN if ran[name]), [])


@tag("walk")
@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class ListedPageTests(TestCase):
    """No visit to a page the navigation lists sends a statement twice over the example
    estate, whose lists hold what the bench's leave out (agents, messages, events), nor
    over an extension's demo where the suite is composed."""

    # A failure names every statement sent twice.
    maxDiff = None

    def test_no_listed_page_sends_a_statement_twice(self):
        # The second is a day a merged setup waits to be applied, with the app updates after it.
        with throwaway_media():
            for name, _owner in seeds.each_built(("showcase", "app-update-ahead-of-setup")):
                with self.subTest(name):
                    # As a process that has just started and visited each page once.
                    forget()
                    self.assertGreater(page_costs.visit_listed(), 1)
                    with closing(page_costs.as_operator(page_costs.listed_pages())) as walked:
                        found = [_repeated(client, [url]) for url, client in walked]
                    self.assertEqual([each for each in found if each], [])

    def test_runs_costs_the_same_however_many_workflows_are_open(self):
        """What an open row says is read live: a head's commits, an update's work and who
        asked it, a fix's last look. The search reads what each is called too."""

        with throwaway_media(), seeds.built("head-untold"):
            assert_cost_does_not_grow(
                self,
                sizes=(8, 26),
                arrange=_open_to,
                draw=lambda _size: [
                    list_instances(principal=cli_principal(), query=query, limit=100)["items"] for query in ("", "a")
                ],
                rows=lambda found: sum(item["state"] == "open" for item in found[0]),
            )


def _open_to(size: int) -> None:
    """Workflows filed until ``size`` are open: heads with a run that waits, updates whose
    apply failed, and fixes whose finding is yet to be read again."""

    head = WorkflowInstance.objects.filter(workflow="head_apply", ended_at=None)[0]
    preview = head.operations.latest("created_at")
    for index in range(WorkflowInstance.objects.filter(ended_at=None).count(), size):
        flow, state = (
            (Flow("head_apply", f"{preview.resource.key}@{index:040x}"), "queued"),
            (Flow("app_update", f"example/homelab#{index}", _MOVES), "failed"),
            (Flow("finding_run", f"finding:example:machine:{index}"), "succeeded"),
        )[index % 3]
        work = OperationRequest.objects.create(
            resource=preview.resource,
            action="run",
            input=preview.input if state == "queued" else {"hosts": [], "parameters": {}},
            state=state,
            requested_actor="controller",
            requested_interface=CONTROLLER_INTERFACE,
            idempotency_key=f"example-open-{index}",
            traceparent=f"00-{index:032x}-{index:016x}-01",
            completed_at=None if state == "queued" else timezone.now(),
        )
        file_in(work, flow)


_MOVES = Carried(names={"repository": "example/homelab"}, moves=(Move(what="example"),))
