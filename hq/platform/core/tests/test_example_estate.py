"""The example estate reads like an HQ that has run for months: every page the
navigation offers has something on it, its history is spread over that time by
the people and machines that made it, through the doors they come through, and
every action its records offer can be pressed."""

from collections import defaultdict
from datetime import timedelta
from unittest import mock
from urllib.parse import unquote, urljoin, urlsplit

from django.db.models import Q
from django.test import Client, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.analytics import services as analytics
from hq.domains.contacts import inbox
from hq.domains.content.models import PAGE_TYPES, WRITEUP_TYPES, ContentItem
from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.join_keys import keys_of
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS, STORED_KINDS
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.domains.jobs.views import JobListView
from hq.platform.application import adoption, approval_review, github_profile, held_answer, roles
from hq.platform.application.action_items import item_key
from hq.platform.application.attention import APPROVALS, INFRASTRUCTURE
from hq.platform.application.automation_adoption import catch_up
from hq.platform.application.automation_runs import readers, resource_key
from hq.platform.application.change_flow import CHANGE
from hq.platform.application.connections.rows import connection_rows
from hq.platform.application.dashboard import estate_rows, readable_queue, work_queue
from hq.platform.application.facts import part_refusals
from hq.platform.application.findings.derived import raised_findings
from hq.platform.application.findings.model import matter_key
from hq.platform.application.findings.read import findings
from hq.platform.application.front_doors import door_of
from hq.platform.application.infrastructure import serialize_resource
from hq.platform.application.inventory_testing import store
from hq.platform.application.linked_accounts import linked_login
from hq.platform.application.markup_testing import all_elements, elements, select, within
from hq.platform.application.page_reads import pages_reading, readers as connections_reading
from hq.platform.application.projection import projection_scope
from hq.platform.application.resource_capabilities import kind_converges, resource_capabilities
from hq.platform.application.role_choices import Role
from hq.platform.application.security import (
    API_INTERFACE,
    MCP_INTERFACE,
    WEB_INTERFACE,
    cli_principal,
    web_principal,
)
from hq.platform.application.topology import derive_topology
from hq.platform.core import seeds
from hq.platform.core.audit import ANONYMOUS, audited_labels
from hq.platform.core.example_estate import LEFT_ON_PURPOSE, automation, failures, infra
from hq.platform.core.example_estate.agents import AGENT, REWRITE, example_viewer
from hq.platform.core.example_estate.names import MACHINE, SERVICES
from hq.platform.core.example_estate.rehearsals import RUNNING
from hq.platform.core.example_estate.testing import as_production, sign_in, throwaway_media
from hq.platform.core.models import AgentIdentity, AuditLog, LinkedAccount
from hq.platform.core.test_runner import TEST_INTERFACE
from hq.platform.core.testing import declare
from hq.platform.core.tests.browser.estate_pages import (
    each_route,
    estate_pages,
    fragments_of,
    landings,
    links_in,
    press_each,
)

# The operation a test's arrangement is bound under (``test_runner.bind_test_arrangement``).
ARRANGEMENT = "test"
# A capability no role grants.
UNHELD = "example.unheld"
State = OperationRequest.State


@tag("walk")
@override_settings(**seeds.get("showcase").settings)
class ExampleEstateTests(TestCase):
    """The estate built once, and each page a walk of it lands on asked for once."""

    @classmethod
    def setUpTestData(cls):
        # The receipts' files stay where the seed wrote them, so a page finds them.
        cls.enterClassContext(throwaway_media())
        with seeds.built("showcase") as owner:
            cls.user = owner
        # One more request failed, since the running release went live.
        ((*request, _age, view),) = failures.FAILURES
        failures.raised(owner, ((*request, timedelta(hours=2), view),))
        client = Client()
        sign_in(client, owner)
        cls.landed = {address: page.content.decode() for address, page in landings(client.get, estate_pages()).items()}

    def setUp(self):
        # Outside a request, this process reads the catalog seeded for the test.
        catch_up()
        sign_in(self.client, self.user)
        self.machine = reverse("control_plane:machine", args=[MACHINE])
        self.procedure = reverse("command", args=[f"automation.{automation.CACHE_FLUSH}.run"])

    def signed_in(self):
        client = Client()
        sign_in(client, self.user)
        return client

    def page(self, url, user=None):
        if user:
            self.client.force_login(user)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        return page

    def runs(self, *conditions, **lookups):
        return OperationRequest.objects.filter(*conditions, action=OperationRequest.Action.RUN, **lookups)

    # ----- What the pages read is there, whole, and a record HQ cannot read stops none of them.

    def test_every_source_a_page_reads_holds_something(self):
        self.assertTrue(analytics.coverage_summary(days=28)["complete"])
        published = ContentItem.objects.filter(content_type__in=WRITEUP_TYPES | PAGE_TYPES)
        self.assertTrue(published.filter(content_type__in=PAGE_TYPES).exists())
        for item in published:
            with self.subTest(item=item.slug):
                self.assertGreater(analytics.item_traffic(item.published_url)["pageviews"], 0)
        # The upgrade drill loads each snapshot a release wrote through the next
        # release's shapes (tools/pipeline/image-health.sh), so a kind the
        # estate leaves out is one whose shape can tighten unseen.
        held = set(ProviderInventory.objects.values_list("kind", flat=True))
        self.assertEqual(sorted(set(OBSERVATIONS) - held), [])
        self.assertEqual(inbox.current().state, inbox.OK)
        self.assertTrue(inbox.current().rows)
        self.assertTrue(github_profile.profile(linked_login(self.user, LinkedAccount.Provider.GITHUB))["watched"])
        for kind, spec in OBSERVATIONS.items():
            if spec.read_by == "run":
                with self.subTest(kind=kind):
                    self.assertTrue(readers(kind), "a read whose sidecar names it, asking for no input")

    def test_a_stored_record_its_schema_refuses_is_named_and_stops_no_page(self):
        """One an older contract wrote, beside the others of every kind."""

        for row in ProviderInventory.objects.all():
            ProviderInventory.objects.filter(pk=row.pk).update(records=[*row.records, "of an older contract"])

        pages = landings(self.client.get, estate_pages())

        self.assertEqual({page.status_code for page in pages.values()}, {200})
        refused = {part.kind for part in part_refusals() if "not the shape HQ reads" in part.reason}
        read = ProviderInventory.objects.filter(connected=True, reachable=True).values_list("kind", flat=True)
        self.assertEqual(refused, set(read) & STORED_KINDS)
        self.assertTrue([at for at, page in pages.items() if "not the shape HQ reads" in page.content.decode()])
        # A record's keys alone put it on the page of each thing they name.
        hostname, *_ = max(SERVICES, key=lambda service: len(service[0]))
        for page, named in (
            (reverse("control_plane:machine", args=[MACHINE]), lambda keys: MACHINE in keys.machines),
            (reverse("control_plane:service", args=[hostname]), lambda keys: hostname in keys.hostnames),
        ):
            keyed = {
                OBSERVATIONS[row.kind].label
                for row in ProviderInventory.objects.filter(kind__in=OBSERVATIONS)
                if any(named(keys_of(record)) for record in row.loaded)
            }
            with self.subTest(page=page):
                self.assertTrue(keyed)
                self.assertLessEqual(keyed, {fold.words for fold in all_elements(pages[page]) if fold.tag == "summary"})

    def test_the_map_says_a_change_waits_to_apply_exactly_where_the_api_does(self):
        """And says nothing of applying a record of a kind HQ applies nothing to."""

        held = {record.id: record for node in derive_topology(principal=cli_principal()).nodes for record in node.held}
        for resource in ManagedResource.objects.all():
            if (record := held.get(f"resource:{resource.key}")) is None:
                continue
            with self.subTest(record=resource.key):
                if kind_converges(resource.kind) is None:
                    self.assertIsNone(record.applied)
                behind = record.applied == "Your last change is not applied yet"
                self.assertEqual(behind, not serialize_resource(resource)["in_sync"])

    def test_what_the_controller_reads_of_its_host_is_on_the_machine_it_runs_on(self):
        # Production's controller reports as its machine's hostname, so what it
        # reads of that machine is said on the machine's page. The estate's
        # runs on one machine, beside HQ; a machine no controller reads says
        # its own health, on its own page.
        infra.root_filled()
        infra.restart_waiting()
        principal = web_principal(self.user)
        nodes = derive_topology(principal=principal).nodes
        machines = {node.id for node in nodes if node.kind == "machine"}
        (machine,) = [node.id for node in nodes if node.kind == "machine" and node.label == MACHINE]
        host = [
            finding
            for finding in findings(principal=principal)["findings"]
            if (finding["scope"] or "").startswith("host.")
        ]
        page = self.page(reverse("control_plane:machine", args=[MACHINE]))
        raised = " ".join(unquote(row.attrs["data-origin"]) for row in select(page, "data-origin"))

        self.assertEqual([node.id for node in nodes if node.kind == "controller"], [])
        self.assertLessEqual({finding["node"] for finding in host}, machines)
        read = {finding["rule"] for finding in host if finding["node"] == machine}
        self.assertLessEqual({"filesystem-nearly-full", "reboot-pending"}, read)
        self.assertEqual([rule for rule in read if f"finding:{rule}:{machine}" not in raised], [])

    def test_a_name_one_reading_holds_twice_is_one_item_and_no_source_repeats_a_key(self):
        # The queue knows an item by its key; a source answering two under one
        # has given it one item it cannot tell apart, row or dismissal. An edge
        # certificate whose renewal is failing, beside the one it replaced,
        # which has run out: one name held twice by one reading.
        kind = "cloudflare.edge_certificate"
        (edge, *_rest) = ProviderInventory.objects.get(kind=kind).records
        held_twice = f"legacy.{edge['zone']}"
        store(
            kind,
            edge,
            *(
                {
                    **edge,
                    "id": f"example-advanced-{days}",
                    "hosts": [held_twice],
                    "expires_on": (timezone.now() + timedelta(days=days, hours=1)).isoformat(),
                }
                for days in (5, -3)
            ),
        )

        page = self.page(reverse("action_items"))

        ids = [element.attrs["id"] for element in all_elements(page) if element.attrs.get("id")]
        self.assertEqual(sorted({name for name in ids if ids.count(name) > 1}), [])
        # The name is judged by the certificate that serves it, the newer one,
        # and raised once: by the finding, which names it among what it serves.
        (item,) = [
            item
            for group in page.context["view"].groups
            for item in group["items"]
            if held_twice in " ".join((item["title"], *(fact["value"] for fact in item["evidence"])))
        ]
        self.assertIn("expires in 5\xa0days", item["title"])
        with projection_scope():
            keys = [item["key"] for item in work_queue()]
        self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])

    # ----- Each event came through the door its real counterpart comes through, dated as its
    # record says.

    def test_every_event_names_who_acted_through_the_door_they_come_through(self):
        events = AuditLog.objects.all()
        doors = lambda rows: set(rows.values_list("interface", flat=True))  # noqa: E731
        asked = [str(pk) for pk in ApprovalRequest.objects.filter(requested_actor=AGENT).values_list("pk", flat=True)]

        self.assertEqual([str(event) for event in events if event.actor_label == ANONYMOUS], [])
        harness = events.filter(Q(interface=TEST_INTERFACE) | Q(metadata__operation=ARRANGEMENT))
        self.assertEqual([str(event) for event in harness], [])
        # What an agent did for the owner names them too, with the agent as its actor.
        self.assertEqual(doors(events.filter(user=self.user, actor=self.user.get_username())), {WEB_INTERFACE})
        self.assertLessEqual(doors(events.filter(actor=AGENT)), {API_INTERFACE, MCP_INTERFACE})
        self.assertEqual(doors(events.filter(object_id__in=asked, action=AuditLog.Action.CREATED)), {MCP_INTERFACE})
        self.assertLessEqual(
            {self.user.get_username(), AGENT, runner.SCHEDULER}, {event.actor_label for event in events}
        )

    def test_the_log_spans_months_and_each_event_is_dated_as_its_record_says(self):
        events, now = AuditLog.objects.all(), timezone.now()
        moments = [event.created_at for event in events]
        self.assertLess(min(moments), now - timedelta(days=180))
        self.assertLessEqual(max(moments), now)
        # Each thing done by hand is a request of its own.
        days = defaultdict(set)
        for operation, at in events.filter(user=self.user).values_list("operation_id", "created_at"):
            days[operation].add(at.date())
        self.assertNotIn("", days)
        self.assertEqual({operation: on for operation, on in days.items() if len(on) > 1}, {})
        # The Agents page reads the record and the audit log reads the event.
        label = audited_labels()[AgentIdentity]
        for identity in AgentIdentity.objects.all():
            for action, moment in (
                (AuditLog.Action.CREATED, identity.first_seen),
                (AuditLog.Action.UPDATED, identity.blocked_at),
            ):
                if moment is None:
                    continue
                with self.subTest(agent=identity.pk, action=action):
                    told = events.filter(object_type=label, object_id=str(identity.pk), action=action)
                    self.assertEqual(
                        {timezone.localdate(event.created_at) for event in told}, {timezone.localdate(moment)}
                    )

    def test_each_scheduled_run_is_one_row_dated_to_when_it_ended(self):
        for job in Job.objects.filter(actor=runner.SCHEDULER, finished_at__isnull=False):
            with self.subTest(kind=job.kind):
                (ending,) = AuditLog.objects.filter(object_type=runner.AUDIT_TYPE, object_id=str(job.pk))
                self.assertEqual(ending.created_at, job.finished_at)

    # ----- A set-up HQ acting through its connections: every action a record offers is enabled and
    # rests on what it did.

    def test_every_action_a_record_offers_is_enabled(self):
        """Only a fact of a record's own kind holds one back: removing a kind
        HQ cannot remove at its provider."""

        manages = adoption.manages_through()
        for resource in ManagedResource.objects.order_by("key"):
            found = resource_capabilities(resource, manages=manages)
            with self.subTest(resource=resource.key):
                self.assertEqual({verb: each.reason for verb, each in found.actions.items() if not each.enabled}, {})
                if not PROVIDERS[resource.kind].removal_gap:
                    self.assertNotEqual(found.removal, "unavailable", found.removal_reason)
        unmanaged = adoption.unmanaged()
        self.assertTrue(unmanaged)
        self.assertEqual([item.identity for item in unmanaged if item.observed_only and not door_of(item.hostname)], [])
        inbox_through = {"connection_ref": inbox.current().database.connection_ref}
        self.assertFalse(adoption.observes_only(inbox.DECLARATION, inbox_through))
        connected = {row.provider for row in connection_rows()}
        for view in pages_reading():
            with self.subTest(page=view.__name__):
                self.assertLessEqual(set(connections_reading(view.page_reads)), connected)

    def test_every_press_a_walked_page_or_its_parts_draw_rests_on_what_it_did(self):
        """Each press a walked page or a part of one draws enabled, pressed once
        as a page's script sends it, in a session of its own: none rests on an
        error, nor on its command's form again, which would ask for it twice.
        Each part is asked at the address of the page that holds it, its query
        included, so the view hands it what it draws whatever else that address
        opens."""

        def ask(client, url, **headers):
            response = client.get(url, follow=True, **headers)
            if address in self.landed:
                self.assertEqual(response.status_code, 200, f"{url} {headers}")
            return response

        pages = dict(self.landed)
        for record in each_route(list(pages), lambda at: links_in(at, [pages.get(at, "")])):
            page = self.client.get(record)
            if page.status_code == 200 and "html" in page.get("Content-Type", ""):
                pages[record] = page.content.decode()
            else:
                # A file it streams stays open until read to its end.
                page.getvalue()
        drawn, asked = {}, set()
        for address, body in pages.items():
            parts: dict = {}
            fragments_of(self.client, address, body, parts, ask)
            drawn[address] = (body, *parts.values())
            asked |= parts.keys()
        self.assertIn((f"{reverse('agent_policy')}?open=mcp_endpoint", "every_rule"), asked)

        walk = press_each(drawn, self.signed_in)

        self.assertTrue(walk.pressed)
        self.assertEqual(walk.wrong, {})

    def test_each_folded_part_a_walked_page_holds_is_walked_opened(self):
        # A fold's part is drawn only once opened, which the walk's load never
        # does, so the page drawn with it open (the address its placeholder falls
        # back to, the page's own with a query) is walked in its own right. A
        # fallback to another page is that page's to walk.
        opened = (
            urlsplit(urljoin(address, region.attrs["data-fragment-fallback"]))._replace(fragment="")
            for address, body in self.landed.items()
            for region in select(body, "data-fragment-fallback")
        )
        walked = {urlsplit(at).path for at in self.landed}
        folded = {page.geturl() for page in opened if page.query and page.path in walked}

        self.assertIn(f"{reverse('agent_policy')}?open=mcp_endpoint", folded)
        self.assertLessEqual(folded, set(self.landed))

    def test_each_held_request_reads_as_what_approving_it_does(self):
        """Its card links the record it acts on by name; a record's change
        reads as a before and after."""

        waiting = held_answer.pending(principal=cli_principal())
        for held in waiting:
            card = approval_review.review(held, cli_principal())
            with self.subTest(capability=held.capability):
                page = self.client.get(reverse("approvals:request", args=[held.pk]), follow=True)
                # Its own fact, or the field whose value names it.
                record = card["resource_url"] or next((row.url for row in card["preview"].rows if row.url), "")
                self.assertTrue(record, "every held request the estate seeds acts on a record")
                self.assertTrue(
                    [link for link in elements(page, "a") if link.attrs.get("href") == record and link.words],
                    "the aside's link says where it goes",
                )
        (rewrite,) = (held for held in waiting if held.target == REWRITE)
        preview = approval_review.preview(rewrite)
        self.assertEqual(rewrite.requested_actor, AGENT)
        self.assertTrue(preview.compares, "a person reads what is there now beside what would be")
        self.assertTrue(preview.rows)
        self.assertFalse(preview.lines)

    # ----- Its runs, carried out through the paths a real one takes, and what a page that lists
    # them shows of them to whom.

    def test_a_reader_jobs_refuses_sees_no_run_and_one_the_log_refuses_no_error(self):
        viewer = example_viewer()
        self.assertEqual(roles.role_of(viewer), Role.VIEWER)
        # The machine page is a viewer's to read, a procedure's page only an
        # operator's; Jobs is made to need what neither holds.
        for user, url in ((viewer, self.machine), (self.user, self.procedure)):
            with self.subTest(page=url):
                allowed = self.page(url, user)
                with mock.patch.object(JobListView, "required_capability", UNHELD, create=True):
                    refused = self.page(url, user)
                    self.assertEqual(self.client.get(reverse("jobs:list")).status_code, 403)

                self.assertTrue(_states(allowed))
                self.assertTrue(_evidence(allowed))
                self.assertFalse(select(refused, "id", "runs"))
        release = reverse("releases:detail", args=[RUNNING.sha])
        self.assertTrue(select(self.page(release, self.user), "id", "errors"))
        self.assertFalse(select(self.page(release, viewer), "id", "errors"))

    def test_a_list_of_runs_is_drawn_again_while_one_it_shows_has_yet_to_end(self):
        def live(url):
            (section,) = select(self.page(url), "id", "runs")
            return section.attrs.get("data-fragment-live")

        runs = self.runs(input__operation=automation.CACHE_FLUSH, input__hosts=[MACHINE])
        OperationRequest.objects.filter(state__in=(State.QUEUED, State.CLAIMED)).update(
            state=State.CANCELLED, completed_at=timezone.now(), lease=None
        )
        self.assertEqual([live(url) for url in (self.machine, self.procedure)], [None, None])

        runs.filter(pk=runs.latest("created_at").pk).update(
            state=State.QUEUED, completed_at=None, claimed_by="", claimed_at=None
        )
        self.assertEqual([live(url) for url in (self.machine, self.procedure)], ["run", "run"])

    def test_a_playbook_s_runs_say_which_were_previews(self):
        previewed, ran = self.runs(input__operation=automation.CACHE_FLUSH).order_by("-created_at", "-id")[:2]
        for run, check in ((previewed, True), (ran, False)):
            run.input = {**run.input, "check": check}
            run.save(update_fields=["input"])

        rows = {
            element.attrs["href"].rstrip("/").rsplit("/", 1)[-1]: next(
                row.words for row in reversed(element.ancestors) if row.tag == "tr"
            )
            for element in within(self.page(self.procedure), "id", "runs")
            if element.tag == "a" and "/runs/" in element.attrs.get("href", "")
        }
        self.assertIn("Preview", rows[str(previewed.pk)])
        self.assertNotIn("Preview", rows[str(ran.pk)])

    def test_a_procedure_s_record_lives_on_its_command_page_while_the_catalog_names_it(self):
        key = resource_key(automation.CACHE_FLUSH)
        self.assertRedirects(self.client.get(reverse("control_plane:detail", args=[key])), self.procedure)

        # A record the catalog does not name keeps its own page.
        record = ManagedResource.objects.get(key=key)
        dropped = declare(resource_key("example.retired"), record.kind, {**record.spec, "operation": "example.retired"})
        self.page(reverse("control_plane:detail", args=[dropped.key]))


class LeftToDoTests(TestCase):
    def test_it_raises_exactly_what_is_left_on_purpose_and_each_offers_a_press(self):
        """A homelab run well, as production answers it: each thing left to
        do is there on purpose, and HQ carries it out."""

        with throwaway_media(), as_production(), seeds.built("showcase") as owner, projection_scope():
            (held,) = held_answer.pending(principal=cli_principal())
            queue = {item["key"]: item["presses"] for item in readable_queue(web_principal(owner))}
            # What a page draws of its findings, those the queue leaves out included.
            raised = {row["key"] for row in estate_rows(raised_findings(principal=cli_principal()), cli_principal())}
        left = {item_key(INFRASTRUCTURE, matter_key(*finding)) for finding in LEFT_ON_PURPOSE}

        self.assertEqual(held.target, REWRITE)
        self.assertEqual(len(left), 2)
        self.assertEqual(raised, left)
        self.assertEqual(queue.keys(), left | {item_key(APPROVALS, matter_key(CHANGE.name, str(held.pk)))})
        self.assertEqual([key for key, presses in queue.items() if not presses], [])


def _evidence(page) -> list[str]:
    """The words each run's open line holds, on a page's list of runs."""

    return [element.words for element in within(page, "id", "runs") if "row-below" in element.classes]


def _states(page) -> list[str]:
    """The words of each status a page's runs draw, outside what they hold back."""

    return [
        element.words
        for element in within(page, "id", "runs")
        if "pill" in element.classes
        and not any("row-below" in ancestor.classes for ancestor in (*element.ancestors, element))
    ]
