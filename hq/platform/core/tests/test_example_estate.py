"""The example estate reads like an HQ that has run for months: every page the
navigation offers has something on it, and its history is spread over that
time by the people and machines that made it."""

from datetime import timedelta
from urllib.parse import unquote, urljoin, urlsplit

from django.test import Client, TestCase, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.analytics import services as analytics
from hq.domains.analytics.models import RumDaily
from hq.domains.contacts import inbox
from hq.domains.content.models import PAGE_TYPES, WRITEUP_TYPES, ContentItem
from hq.domains.control_plane.models import ManagedResource, OperationRequest, OperationState
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.join_keys import keys_of
from hq.domains.control_plane.playbook_models import SourceProposal
from hq.domains.control_plane.provider_adapters.pocket_id import in_words
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import STORED_KINDS
from hq.domains.expenses.models import Expense
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.platform.application import approval_review, github_profile, held_answer
from hq.platform.application.automation_adoption import ADOPT
from hq.platform.application.facts import part_refusals
from hq.platform.application.findings.derived import findings
from hq.platform.application.linked_accounts import GITHUB, linked_login
from hq.platform.application.markup_testing import all_elements, elements, select, within
from hq.platform.application.page_body import Section
from hq.platform.application.role_choices import Role
from hq.platform.application.security import WEB_INTERFACE, cli_principal, web_principal
from hq.platform.application.topology import derive_topology
from hq.platform.core import seeds
from hq.platform.core.audit import ANONYMOUS, audited_labels
from hq.platform.core.example_estate import automation
from hq.platform.core.example_estate.agents import AGENT, NOT_CARRIED, REWRITE
from hq.platform.core.example_estate.names import MACHINE, SERVICES
from hq.platform.core.example_estate.testing import sign_in, throwaway_media
from hq.platform.core.models import AgentIdentity, AuditLog
from hq.platform.core.tests.browser.estate_pages import (
    each_route,
    estate_pages,
    fragments_of,
    landings,
    links_in,
    press_each,
)


@tag("walk")
class ExampleEstateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard") as owner:
            cls.user = owner

    def test_every_published_item_has_visits_and_the_site_a_full_quarter(self):
        self.assertTrue(analytics.coverage_summary(days=28)["complete"])
        published = ContentItem.objects.filter(content_type__in=WRITEUP_TYPES | PAGE_TYPES)
        self.assertTrue(published.filter(content_type__in=PAGE_TYPES).exists())
        for item in published:
            with self.subTest(item=item.slug):
                self.assertGreater(analytics.item_traffic(item.published_url)["pageviews"], 0)

    def test_each_breakdown_of_a_day_s_views_adds_up_to_them(self):
        # A visit always has a country, a device, a browser and a system; a
        # referrer it may lack.
        totals: dict[tuple, int] = {}
        for row in RumDaily.objects.exclude(dimension="referrer"):
            key = (row.date, row.dimension)
            totals[key] = totals.get(key, 0) + row.pageviews
        days = {day for day, _dimension in totals}
        self.assertTrue(days)
        for day in days:
            by = {dimension: views for (when, dimension), views in totals.items() if when == day}
            with self.subTest(day=day):
                self.assertEqual(set(by.values()), {by["path"]}, by)

    def test_it_holds_a_snapshot_of_every_reading_hq_declares(self):
        # The upgrade drill loads each one a release wrote through the next
        # release's shapes (tools/pipeline/image-health.sh), so a kind the
        # estate leaves out is one whose shape can tighten unseen.
        held = set(ProviderInventory.objects.values_list("kind", flat=True))

        self.assertEqual(sorted(set(OBSERVATIONS) - held), [])

    def test_a_stored_record_its_schema_refuses_is_named_and_stops_no_page(self):
        """One an older contract wrote, beside the others of every kind."""

        for row in ProviderInventory.objects.all():
            ProviderInventory.objects.filter(pk=row.pk).update(records=[*row.records, "of an older contract"])
        client = Client()
        sign_in(client, self.user)

        pages = landings(client.get, estate_pages())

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

        from hq.platform.application.infrastructure import serialize_resource
        from hq.platform.application.resource_capabilities import kind_converges

        held = {record.id: record for node in derive_topology(principal=cli_principal()).nodes for record in node.held}
        for resource in ManagedResource.objects.all():
            if (record := held.get(f"resource:{resource.key}")) is None:
                continue
            with self.subTest(record=resource.key):
                if kind_converges(resource.kind) is None:
                    self.assertIsNone(record.applied)
                behind = record.applied == "Your last change is not applied yet"
                self.assertEqual(behind, not serialize_resource(resource)["in_sync"])

    def test_the_contact_inbox_is_read_and_holds_mail(self):
        current = inbox.current()

        self.assertEqual(current.state, inbox.OK)
        self.assertTrue(current.rows)

    def test_the_sign_in_names_a_github_account_whose_stars_were_read(self):
        login = linked_login(self.user, GITHUB)

        self.assertTrue(login)
        self.assertTrue(github_profile.profile(login)["watched"])

    def test_the_audit_log_spans_months_by_the_operator_an_agent_and_the_scheduler(self):
        events = AuditLog.objects.all()
        now = timezone.now()

        self.assertLess(min(event.created_at for event in events), now - timedelta(days=180))
        self.assertLessEqual(max(event.created_at for event in events), now)
        self.assertLessEqual(
            {self.user.get_username(), AGENT, runner.SCHEDULER}, {event.actor_label for event in events}
        )

    def test_a_scheduled_run_that_changed_records_holds_what_it_changed(self):
        changed = [
            job
            for job in Job.objects.filter(actor=runner.SCHEDULER)
            if AuditLog.objects.filter(operation_id=str(job.pk)).exclude(object_id=str(job.pk)).count() > 1
        ]

        self.assertTrue(changed, "an event in the log opens to the records it changed")

    def test_the_owner_signs_in_to_a_gates_client_through_the_web(self):
        sign_in(Client(), self.user)

        login = AuditLog.objects.filter(action=AuditLog.Action.LOGIN).latest("pk")
        self.assertEqual((login.user, login.interface), (self.user, WEB_INTERFACE))

    def test_every_event_names_who_acted(self):
        nameless = [str(event) for event in AuditLog.objects.all() if event.actor_label == ANONYMOUS]

        self.assertEqual(nameless, [])

    def test_each_scheduled_run_is_one_row_dated_to_when_it_ended(self):
        for job in Job.objects.filter(actor=runner.SCHEDULER, finished_at__isnull=False):
            with self.subTest(kind=job.kind):
                (ending,) = AuditLog.objects.filter(object_type=runner.AUDIT_TYPE, object_id=str(job.pk))
                self.assertEqual(ending.created_at, job.finished_at)

    def test_each_agent_and_device_event_is_dated_as_its_record_says(self):
        # The Agents page reads the record and the audit log reads the event;
        # both say when it happened.
        labels = audited_labels()
        said = {}
        for identity in AgentIdentity.objects.all():
            said[(labels[AgentIdentity], identity.pk, AuditLog.Action.CREATED)] = identity.first_seen
            if identity.blocked_at:
                said[(labels[AgentIdentity], identity.pk, AuditLog.Action.UPDATED)] = identity.blocked_at
        for (label, pk, action), moment in said.items():
            with self.subTest(label=label, pk=pk, action=action):
                events = AuditLog.objects.filter(object_type=label, object_id=str(pk), action=action)
                self.assertTrue(events.exists())
                for event in events:
                    self.assertEqual(timezone.localdate(event.created_at), timezone.localdate(moment))

    def test_the_agents_page_draws_every_state_a_rule_and_an_agent_can_be_in(self):
        from hq.platform.application.capability_policy import Rule

        client = Client()
        sign_in(client, self.user)
        page = client.get(reverse("agent_policy"), {"all": 1})

        # A rule is each state of a ``Rule``, or the default, each said in its tone.
        chosen = [
            element
            for element in within(page, "data-policy")
            if element.tag == "option" and "selected" in element.attrs
        ]
        self.assertEqual({option.attrs["value"] for option in chosen}, {"", *Rule})
        for option in chosen:
            (setting,) = [element for element in option.ancestors if element.tag == "select"]
            self.assertIn(
                f"tone-{Rule(option.attrs['value']).tone if option.attrs['value'] else 'neutral'}", setting.classes
            )
        self.assertTrue(select(page, "data-unavailable"), "a cell past an agent's grant")
        # An agent a viewer signed in: what of its grant is in force, and what is beyond their role.
        row = " ".join(element.words for element in within(page, "data-client", "calendar-reader"))
        self.assertTrue(within(page, "data-role", "viewer"))
        self.assertIn("beyond riley's role: Write calendar", row)
        # An agent whose last sign-in did not carry a permission HQ offers, named with its fix.
        missing = select(page, "data-missing")
        self.assertTrue(missing, "an agent missing a permission")
        self.assertTrue([element for element in missing if in_words(NOT_CARRIED) in element.words])
        # Where an agent stands from its registration on, and what Pocket ID holds for it past its grant.
        stands = {row.attrs["data-admission"] for row in select(page, "data-admission")}
        self.assertLessEqual({"not_granted", "ready", "granting", "device_waits", "allowed", "blocked"}, stands)
        self.assertTrue(select(page, "data-undeclared"), "a permission given only in Pocket ID")

    def test_dev_look_signs_in_as_a_viewer_the_estate_holds(self):
        from hq.platform.application import roles
        from hq.platform.core.example_estate.agents import example_viewer

        viewer = example_viewer()

        self.assertNotEqual(viewer, self.user)
        self.assertEqual(roles.role_of(viewer), Role.VIEWER)

    def test_the_agents_page_draws_every_standing_a_device_can_be_in(self):
        from hq.platform.application.agent_devices import DeviceStanding
        from hq.platform.application.markup_testing import select

        client = Client()
        sign_in(client, self.user)
        page = client.get(reverse("agent_policy"))

        drawn = {row.attrs["data-device-standing"] for row in select(page, "data-device-standing")}
        # Unplaced is a call on no device, which has no row.
        self.assertEqual(drawn, {standing.value for standing in DeviceStanding} - {DeviceStanding.UNPLACED.value})
        self.assertTrue(select(page, "data-prompt"), "a device waits for the owner")

    def test_the_agents_held_request_reads_as_a_before_and_after(self):
        (held,) = (held for held in held_answer.pending(principal=cli_principal()) if held.target == REWRITE)
        preview = approval_review.preview(held)

        self.assertEqual(held.requested_actor, AGENT)
        self.assertTrue(preview.compares, "a person reads what is there now beside what would be")
        self.assertTrue(preview.rows)
        self.assertFalse(preview.lines)

    def test_the_newest_scan_waits_for_a_person_marks_what_it_widens_and_reads_each_procedure_apart(self):
        from hq.platform.application.automation_sources import standing

        pending = standing().pending
        self.assertIsNotNone(pending, "a commit newer than the one adopted waits")
        self.assertEqual(pending.proposal.revision, automation.WIDENED_REVISION)
        groups = {group.label: group for group in pending.preview.groups}

        self.assertTrue(
            pending.unmarked or any(group.widens for group in groups.values()),
            "a widening is marked before anything is adopted",
        )
        self.assertEqual(set(groups), {procedure["title"] for procedure in automation.PROCEDURES + automation.WIDENED})
        self.assertTrue(any(group.changed for group in groups.values()))
        self.assertTrue(pending.preview.unchanged, "a playbook that stays is named")
        self.assertFalse([held for held in held_answer.pending(principal=cli_principal()) if held.capability == ADOPT])

    def test_every_reading_only_a_run_takes_has_a_playbook_hq_runs_to_take_it(self):
        from hq.platform.application.automation_adoption import catch_up
        from hq.platform.application.automation_runs import readers

        catch_up()

        for kind, spec in OBSERVATIONS.items():
            if spec.read_by == "run":
                with self.subTest(kind=kind):
                    self.assertTrue(readers(kind), "a read whose sidecar names it, asking for no input")

    def test_each_held_request_s_card_links_the_record_it_acts_on_by_name(self):
        client = Client()
        sign_in(client, self.user)

        for held in held_answer.pending(principal=cli_principal()):
            with self.subTest(capability=held.capability):
                page = client.get(reverse("approvals:request", args=[held.pk]), follow=True)

                # Its own fact, or the field whose value names it.
                card = approval_review.review(held, cli_principal())
                record = card["resource_url"] or next((row.url for row in card["preview"].rows if row.url), "")
                self.assertEqual(page.status_code, 200)
                self.assertTrue(record, "every held request the estate seeds acts on a record")
                self.assertTrue(
                    [link for link in elements(page, "a") if link.attrs.get("href") == record and link.words],
                    "the aside's link says where it goes",
                )

    def test_the_repository_was_scanned_into_a_proposal_hq_cannot_adopt_and_once_failed(self):
        scans = OperationRequest.objects.filter(action=OperationRequest.Action.SCAN)

        self.assertTrue(
            any(procedure["problems"] for proposal in SourceProposal.objects.all() for procedure in proposal.procedures)
        )
        self.assertTrue(scans.filter(state=OperationState.FAILED).exists())

    def test_one_container_runs_by_tag_alone_and_is_asked_to_be_pinned_without_being_behind(self):
        def containers(rule):
            found = findings(principal=web_principal(self.user), rule=rule)["findings"]
            return [
                fact["value"]
                for finding in found
                if finding["rule"] == rule
                for fact in finding["evidence"]
                if fact["label"] == "Container"
            ]

        (container,) = containers("container-image-unpinned")

        self.assertNotIn(container, containers("container-image-behind"))


@tag("walk")
class WalkedStatesTests(TestCase):
    """Each state the estate keeps for the browser gate to read shows on a page its walk visits."""

    @classmethod
    def setUpTestData(cls):
        # The receipts' files stay where the seed wrote them, so a page finds them.
        cls.enterClassContext(throwaway_media())
        with seeds.built("showcase") as owner:
            cls.user = owner
        # Each page the walk lands on, asked for once and read by every test.
        client = Client()
        sign_in(client, owner)
        cls.landed = {address: page.content.decode() for address, page in landings(client.get, estate_pages()).items()}

    def setUp(self):
        sign_in(self.client, self.user)

    def test_every_press_a_walked_page_draws_rests_on_what_it_did(self):
        """Each press a walked page or a part of one draws enabled, pressed once
        as a page's script sends it, in a session of its own: none rests on an
        error, nor on its command's form again, which would ask for it twice."""

        def ask(client, url, **headers):
            return client.get(url, follow=True, **headers)

        pages = dict(self.landed)
        for record in each_route(list(pages), lambda at: links_in(at, [pages.get(at, "")])):
            page = self.client.get(record)
            if page.status_code == 200 and "html" in page.get("Content-Type", ""):
                pages[record] = page.content.decode()
            else:
                # A file it streams stays open until read to its end.
                page.getvalue()
        drawn = {}
        for address, body in pages.items():
            parts: dict = {}
            fragments_of(self.client, address, body, parts, ask)
            drawn[address] = (body, *parts.values())

        walk = press_each(drawn, self.signed_in)

        self.assertTrue(walk.pressed)
        self.assertEqual(walk.wrong, {})

    def signed_in(self):
        client = Client()
        sign_in(client, self.user)
        return client

    def walked(self, address):
        self.assertIn(address, estate_pages())
        page = self.client.get(address)
        self.assertEqual(page.status_code, 200)
        return page

    def test_a_name_no_declaration_claims_is_listed_with_its_adoption(self):
        from hq.platform.core.example_estate.network import HAND_MADE

        hostname = HAND_MADE["domain"]
        page = self.walked(reverse("control_plane:services"))

        self.assertTrue(select(page, "formaction", reverse("control_plane:adopt", args=[hostname])))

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

    def test_every_part_a_walked_page_fetches_is_drawn_at_that_page_s_address(self):
        # A part is asked at the address of the page that holds it, its query
        # included, so the view hands the part what it draws whatever else
        # that address opens.
        def ask(client, url, **headers):
            response = client.get(url, follow=True, **headers)
            self.assertEqual(response.status_code, 200, f"{url} {headers}")
            return response

        parts = {}
        for address, body in self.landed.items():
            fragments_of(self.client, address, body, parts, ask)

        self.assertIn((f"{reverse('agent_policy')}?open=mcp_endpoint", "every_rule"), parts)

    def test_what_the_controller_reads_of_its_host_is_on_the_machine_it_runs_on(self):
        # Production's controller reports as its machine's hostname, so what it
        # reads of that machine is said on the machine's page. The estate's
        # runs on one machine, beside HQ; a machine no controller reads says
        # its own health, on its own page.
        from hq.platform.core.example_estate.names import MACHINE as CONTROLLER

        principal = web_principal(self.user)
        nodes = derive_topology(principal=principal).nodes
        machines = {node.id for node in nodes if node.kind == "machine"}
        (machine,) = [node.id for node in nodes if node.kind == "machine" and node.label == CONTROLLER]
        host = [
            finding
            for finding in findings(principal=principal)["findings"]
            if (finding["scope"] or "").startswith("host.")
        ]
        page = self.walked(reverse("control_plane:machine", kwargs={"name": CONTROLLER}))
        raised = " ".join(unquote(row.attrs["data-origin"]) for row in select(page, "data-origin"))

        self.assertEqual([node.id for node in nodes if node.kind == "controller"], [])
        read = {finding["rule"] for finding in host if finding["subject"] == machine}
        self.assertLessEqual({"filesystem-nearly-full", "reboot-pending"}, read)
        for finding in host:
            with self.subTest(rule=finding["rule"], subject=finding["subject"]):
                self.assertIn(finding["subject"], machines)
        for rule in read:
            with self.subTest(rule=rule):
                self.assertIn(f"finding:{rule}:{machine}", raised)

    def test_the_unfiled_receipt_s_match_page_offers_its_expense_as_a_row(self):
        from hq.platform.core.example_estate.records import UNFILED, UNFILED_RECEIPT

        vendor, item = UNFILED[1:3]
        expense = Expense.objects.get(vendor=vendor, item=item)
        page = self.walked(reverse("receipts:match", args=[UNFILED_RECEIPT]))

        self.assertIn(str(expense.pk), [field.attrs.get("value") for field in select(page, "name", "related_expense")])

    def test_the_photographed_receipt_s_page_draws_its_picture(self):
        from hq.platform.core.example_estate.records import UNFILED_RECEIPT

        page = self.walked(reverse("receipts:detail", args=[UNFILED_RECEIPT]))

        source = reverse("receipts:picture", args=[UNFILED_RECEIPT])
        self.assertTrue(select(page, "src", source))
        picture = self.client.get(source)
        self.assertEqual(picture["Content-Type"], "image/png")
        self.assertTrue(b"".join(picture.streaming_content).startswith(b"\x89PNG\r\n\x1a\n"))

    def test_an_asset_with_nothing_beside_it_is_its_facts_alone(self):
        from hq.platform.core.example_estate.records import SWITCH_ASSET

        page = self.walked(reverse("assets:detail", kwargs={"slug": SWITCH_ASSET}))

        self.assertEqual(
            [each.heading for each in page.context["sections"] if each.bodies], ["Asset", "Recent changes"]
        )

    def test_each_reports_reading_has_rows(self):
        page = self.walked(reverse("reports:dashboard"))

        held = {each.heading for each in page.context["sections"] if isinstance(each, Section) and each.bodies}
        self.assertLessEqual({"By status", "Assets by category"}, held)

    def test_a_name_one_reading_holds_twice_is_one_item_and_no_source_repeats_a_key(self):
        # The queue knows an item by its key; a source answering two under one
        # has given it one item it cannot tell apart, row or dismissal.
        from hq.domains.control_plane.provider_inventory import ProviderInventory
        from hq.platform.application.dashboard import work_queue
        from hq.platform.application.inventory_testing import store
        from hq.platform.application.projection import projection_scope

        # An edge certificate whose renewal is failing, beside the one it
        # replaced, which has run out: one name held twice by one reading.
        kind = "cloudflare.edge_certificate"
        (edge, *_rest) = ProviderInventory.objects.get(kind=kind).records
        held_twice = f"legacy.{edge['zone']}"
        store(
            kind,
            edge,
            *(
                {**edge, "id": f"example-advanced-{days}", "hosts": [held_twice], "expires_on": when}
                for days, when in ((5, in_days(5)), (-3, in_days(-3)))
            ),
        )

        page = self.walked(reverse("action_items"))

        ids = [element.attrs["id"] for element in all_elements(page) if element.attrs.get("id")]
        self.assertEqual(sorted({name for name in ids if ids.count(name) > 1}), [])
        for fold in select(page, "data-fold-toggle"):
            self.assertTrue(fold.attrs.get("aria-label"), fold)
        # The name is judged by the certificate that serves it, the newer one,
        # and raised once: by the finding, which names it among what it serves.
        (item,) = [
            item
            for group in page.context["view"].groups
            for item in group["items"]
            if held_twice in " ".join((item["label"], *(fact["value"] for fact in item["facts"])))
        ]
        self.assertIn("expires in 5\xa0days", item["label"])
        with projection_scope():
            keys = [item["key"] for item in work_queue()]
        self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])


def in_days(days):
    return (timezone.now() + timedelta(days=days, hours=1)).isoformat()
