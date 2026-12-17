"""What each credential can see: derived from the registries, at a cost that does not grow."""

from contextlib import contextmanager
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS, CONNECTION_KINDS, CONNECTION_LABELS
from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord, ObservationSpec
from hq.domains.control_plane.observations.contract import registry
from hq.domains.control_plane.permissions import Cloudflare, Tailscale
from hq.domains.control_plane.provider_adapters.contracts import (
    CREDENTIAL_REFUSAL,
    PERMISSION_REFUSAL,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS, provider_reads
from hq.platform.application.markup_testing import text
from hq.platform.core.testing import connection, operator
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

from ..connections.catalog import CONTROLLER_CONNECTIONS
from ..connections.credential_sight import (
    NEVER_SWEPT,
    NOT_CONNECTED,
    READABLE,
    REFUSED,
    UNREADABLE,
    credential_sight,
    sight_by_connection,
)
from ..connections.reachable import _controller_contract, describe_connections
from ..inventory import record_inventory


class ExampleRecord(ObservationRecord):
    name: str


EXAMPLE = ObservationSpec(
    "example.account_setting",
    "cloudflare_api",
    "Account setting",
    ExampleRecord,
    requires=(Cloudflare.ACCOUNT_SETTINGS_READ,),
)


@contextmanager
def with_example():
    with mock.patch("hq.domains.control_plane.providers.OBSERVATIONS", registry((*OBSERVATIONS.values(), EXAMPLE))):
        provider_reads.cache_clear()
        try:
            yield
        finally:
            provider_reads.cache_clear()


def sights_by_kind():
    return {(provider.provider, sight.kind): sight for provider in credential_sight() for sight in provider.sights}


def by_provider():
    return {provider.provider: provider for provider in credential_sight()}


class CredentialSightTests(TestCase):
    def test_a_kind_with_no_inventory_row_was_never_swept(self):
        sight = sights_by_kind()[("ssh", "host.perimeter")]

        self.assertEqual(sight.state, NEVER_SWEPT)
        self.assertEqual(sight.source, "reading")

    def test_a_kind_with_no_connection_is_not_connected_rather_than_empty(self):
        ProviderInventory.objects.create(kind="host.perimeter", records=[], connected=False, observed_at=timezone.now())

        sight = sights_by_kind()[("ssh", "host.perimeter")]

        self.assertEqual(sight.state, NOT_CONNECTED)
        self.assertEqual(sight.remedy, "")

    def test_a_readable_kind_carries_its_age_and_record_count(self):
        observed = timezone.now()
        ProviderInventory.objects.create(
            kind="host.perimeter",
            records=[{"record": "a"}, {"record": "b"}],
            observed_at=observed,
        )

        sight = sights_by_kind()[("ssh", "host.perimeter")]

        self.assertEqual(sight.state, READABLE)
        self.assertEqual(sight.records, 2)
        self.assertEqual(sight.observed_at, observed)
        self.assertEqual(sight.remedy, "")

    def test_a_permission_refusal_names_the_permission_it_needs(self):
        ProviderInventory.objects.create(
            kind=EXAMPLE.kind,
            reachable=False,
            refusal=PERMISSION_REFUSAL,
            error="Cloudflare refused the request: Authentication error",
            observed_at=timezone.now(),
        )

        with with_example():
            sight = sights_by_kind()[("cloudflare_api", EXAMPLE.kind)]
            provider = by_provider()["cloudflare_api"]

        self.assertEqual(sight.state, REFUSED)
        self.assertIn(EXAMPLE.requires[0], sight.remedy)
        self.assertIn(EXAMPLE.label, sight.remedy)
        self.assertEqual(provider.credential_refusal, "")

    def test_a_refused_credential_is_said_once_and_offers_no_permission(self):
        for kind in (EXAMPLE.kind, "cloudflare.d1_database"):
            ProviderInventory.objects.create(
                kind=kind,
                reachable=False,
                refusal=CREDENTIAL_REFUSAL,
                error="Cannot use the access token from location: 192.0.2.1",
                observed_at=timezone.now(),
            )

        with with_example():
            provider = by_provider()["cloudflare_api"]
        refused = [sight for sight in provider.sights if sight.refusal]

        self.assertEqual(provider.credential_refusal, "Cannot use the access token from location: 192.0.2.1")
        self.assertEqual({sight.kind for sight in refused}, {EXAMPLE.kind, "cloudflare.d1_database"})
        for sight in refused:
            self.assertEqual(sight.state, REFUSED)
            self.assertEqual(sight.remedy, "")
            self.assertEqual(sight.error, "")

    def test_a_failure_that_is_no_refusal_offers_no_permission(self):
        ProviderInventory.objects.create(
            kind=EXAMPLE.kind,
            reachable=False,
            error="Cloudflare request failed: TimeoutError.",
            observed_at=timezone.now(),
        )

        with with_example():
            sight = sights_by_kind()[("cloudflare_api", EXAMPLE.kind)]

        self.assertEqual(sight.state, UNREADABLE)
        self.assertEqual(sight.remedy, "")
        self.assertEqual(sight.error, "Cloudflare request failed: TimeoutError.")

    def test_more_inventory_rows_cost_no_more_queries(self):
        now = timezone.now()
        ProviderInventory.objects.create(kind="host.perimeter", reachable=False, error="refused", observed_at=now)
        # Kinds a credential sees, so each one read is a sight the answer counts.
        kinds = [sight.kind for provider in credential_sight() for sight in provider.sights][:5]

        def arrange(count):
            ProviderInventory.objects.filter(kind__in=kinds).delete()
            for kind in kinds[:count]:
                ProviderInventory.objects.create(kind=kind, records=[{}], observed_at=now)

        def read(found):
            return len({sight.kind for provider in found for sight in provider.sights if sight.records})

        assert_cost_does_not_grow(
            self, sizes=(1, 5), arrange=arrange, draw=lambda _count: credential_sight(), rows=read
        )

    def test_providers_without_a_connection_are_split_out(self):
        connection("ssh", "edge")

        connected, unconnected = sight_by_connection()

        self.assertEqual(set(connected), {"edge"})
        self.assertEqual(connected["edge"].provider, "ssh")
        self.assertEqual(
            {provider.provider for provider in unconnected},
            set(CONNECTION_CREDENTIALS) - {"ssh"},
        )

    def test_with_nothing_connected_no_provider_is_said_to_be_missing(self):
        self.assertEqual(sight_by_connection(), ({}, ()))


class PerConnectionSightTests(TestCase):
    """Two connections of one provider never show each other's readings."""

    def setUp(self):
        connection("ssh", "edge")
        connection("ssh", "shared-host")
        now = timezone.now()
        ProviderInventory.objects.create(
            kind="host.perimeter",
            records=[{"record": "perimeter", "connection_ref": "edge"}],
            observed_at=now,
        )
        ProviderInventory.objects.create(
            kind="host.edge_reboot",
            records=[{"connection_ref": "edge", "pending": False, "read_at": "2030-01-01T00:00:00Z"}],
            observed_at=now,
        )
        ProviderInventory.objects.create(
            kind="caddy.route",
            records=[
                {"connection_ref": "edge", "domain": name, "upstream": "app:80"}
                for name in ("a.example.com", "b.example.com", "c.example.com")
            ],
            observed_at=now,
        )

    def labels(self, found):
        return {sight.kind: sight.records for sight in found.sights}

    def test_each_connection_counts_only_what_was_read_through_it(self):
        connected, _ = sight_by_connection()

        self.assertEqual(
            self.labels(connected["edge"]),
            {"host.perimeter": 1, "host.edge_reboot": 1, "caddy.route": 3, "automation.login": 0},
        )
        seen = self.labels(connected["shared-host"])
        self.assertNotIn("host.perimeter", seen)
        self.assertNotIn("host.edge_reboot", seen)
        self.assertNotIn("caddy.route", seen)

    def test_the_provider_view_still_counts_every_connection(self):
        found = sights_by_kind()

        self.assertEqual(found[("ssh", "caddy.route")].records, 3)

    def test_a_failed_read_is_said_on_every_connection_it_could_be(self):
        ProviderInventory.objects.filter(kind="host.perimeter").update(reachable=False, error="exit 255")

        connected, _ = sight_by_connection()

        for ref in ("edge", "shared-host"):
            states = {sight.kind: sight.state for sight in connected[ref].sights}
            self.assertEqual(states["host.perimeter"], UNREADABLE)

    def test_more_connections_cost_no_more_queries(self):
        connections = (("ssh", "edge"), ("ssh", "shared-host"), ("cloudflare_api", "dns"))

        def arrange(count):
            ProviderConnection.objects.all().delete()
            for provider, ref in connections[:count]:
                connection(provider, ref)

        assert_cost_does_not_grow(
            self,
            sizes=(1, 3),
            arrange=arrange,
            draw=lambda _count: sight_by_connection(),
            rows=lambda found: len(found[0]),
        )

    def test_a_per_connection_kind_that_names_no_connection_is_refused(self):
        from hq.domains.control_plane.attribution import unattributed_kinds
        from hq.domains.control_plane.connection_kinds import LOGS_IN

        class Unnamed(ObservationRecord):
            record: str

        class Named(ObservationRecord):
            connection_ref: str

        (provider,) = sorted(LOGS_IN)
        observations = registry(
            (
                ObservationSpec("example.unnamed", provider, "Unnamed", Unnamed),
                ObservationSpec("example.named", provider, "Named", Named),
                ObservationSpec("example.other", "tailscale", "Other", Unnamed),
            )
        )

        self.assertEqual(unattributed_kinds(observations, ()), ["example.unnamed"])
        self.assertEqual(unattributed_kinds(OBSERVATIONS, tuple(PROVIDERS.values())), [])


class CanDoTests(TestCase):
    def test_a_provider_can_do_every_reading_it_feeds_with_the_permissions_it_declares(self):
        _, by_provider_names = _controller_contract()
        (family,) = describe_connections(name=CONTROLLER_CONNECTIONS)["connections"]
        described = {ability["name"]: ability for ability in family["abilities"]}

        for kind, spec in OBSERVATIONS.items():
            if not spec.provider:
                continue
            self.assertIn(kind, by_provider_names[spec.provider])
            self.assertEqual(described[kind]["label"], spec.label)
            granted = (described[kind]["required_scopes"], described[kind]["grant"])
            self.assertEqual(granted, (list(spec.requires), CONNECTION_CREDENTIALS.get(spec.provider)))
        self.assertIn("analytics.read", by_provider_names["cloudflare_api"])

    def test_ability_names_are_unique(self):
        abilities, _ = _controller_contract()
        names = [ability.name for ability in abilities]

        self.assertEqual(len(names), len(set(names)))


class RefusalEndToEndTests(TestCase):
    """Controller report, then record_inventory, then what the page is given."""

    def _sweep(self, refusal: str, error: str):
        report = {
            kind: {"ok": False, "records": [], "error": error, "refusal": refusal}
            for kind, spec in OBSERVATIONS.items()
            if spec.provider == "cloudflare_api" and spec.read_by == "controller"
        }
        record_inventory(report)
        return report, by_provider()["cloudflare_api"]

    def test_a_refused_credential_reaches_the_page_as_one_refusal(self):
        report, provider = self._sweep(CREDENTIAL_REFUSAL, "Cannot use the access token from location: 192.0.2.1")

        self.assertTrue(report)
        for kind, found in report.items():
            self.assertEqual(found.get("refusal"), CREDENTIAL_REFUSAL, kind)
        self.assertEqual(
            provider.credential_refusal,
            "Cannot use the access token from location: 192.0.2.1",
        )
        readings = [sight for sight in provider.sights if sight.source == "reading"]
        self.assertTrue(readings)
        for sight in readings:
            self.assertEqual(sight.state, REFUSED)
            self.assertEqual(sight.remedy, "")

    def test_a_missing_permission_reaches_the_page_as_its_remedy(self):
        report, provider = self._sweep(PERMISSION_REFUSAL, "Authentication error")

        for kind, found in report.items():
            self.assertEqual(found.get("refusal"), PERMISSION_REFUSAL, kind)
        self.assertEqual(provider.credential_refusal, "")
        d1 = next(sight for sight in provider.sights if sight.kind == "cloudflare.d1_database")
        spec = OBSERVATIONS["cloudflare.d1_database"]
        self.assertTrue(spec.requires)
        self.assertIn(spec.requires[0], d1.remedy)
        self.assertIn(spec.label, d1.remedy)

    def test_a_refusal_is_cleared_by_a_read_that_succeeds(self):
        record_inventory({"host.perimeter": {"ok": False, "records": [], "error": "x", "refusal": CREDENTIAL_REFUSAL}})
        record_inventory({"host.perimeter": {"ok": True, "records": []}})

        self.assertEqual(ProviderInventory.objects.get(kind="host.perimeter").refusal, "")


class CredentialSightPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        now = timezone.now()
        for ref, provider in (
            ("example-ssh", "ssh"),
            ("example-api", "cloudflare_api"),
            ("example-tailnet", "tailscale"),
        ):
            connection(provider, ref, observed_at=now)
        # Fully readable.
        for kind in ("host.perimeter", "caddy.route"):
            ProviderInventory.objects.create(kind=kind, records=[{"record": "a"}], observed_at=now)
        # The credential itself refused.
        for kind, spec in OBSERVATIONS.items():
            if spec.provider == "cloudflare_api":
                ProviderInventory.objects.create(
                    kind=kind,
                    reachable=False,
                    refusal=CREDENTIAL_REFUSAL,
                    error="Cannot use the access token from location: 192.0.2.1",
                    observed_at=now,
                )
        # One permission refused.
        ProviderInventory.objects.create(
            kind="tailscale.user",
            reachable=False,
            refusal=PERMISSION_REFUSAL,
            error="Tailscale refused the request.",
            observed_at=now,
        )
        # No connection.
        ProviderInventory.objects.create(kind="adguard.rewrite", records=[], connected=False, observed_at=now)

    def rows(self, response):
        return {
            row.instance.connection_ref: row
            for _purpose, rows in response.context["connections"].purposes
            for row in rows
        }

    def test_the_page_shows_each_connection_and_what_it_can_see(self):
        response = self.client.get(reverse("control_plane:connections"))
        rows = self.rows(response)

        self.assertEqual(
            {ref: row.sight.provider for ref, row in rows.items() if ref and row.sight},
            {"example-ssh": "ssh", "example-api": "cloudflare_api", "example-tailnet": "tailscale"},
        )
        # The refusal is the product's words: said once, for the credential.
        self.assertEqual(
            text(response).count(
                "Cloudflare API refused this credential: Cannot use the access token from location: 192.0.2.1"
            ),
            1,
        )
        api = rows["example-api"].sight
        self.assertFalse([sight.remedy for sight in api.sights if sight.remedy])
        (tailnet_user,) = [sight for sight in rows["example-tailnet"].sight.sights if sight.kind == "tailscale.user"]
        self.assertIn(Tailscale.USERS_READ, tailnet_user.remedy)
        said = text(response)
        self.assertIn(tailnet_user.remedy, said)
        readable = {sight.kind for sight in rows["example-ssh"].sight.sights if sight.state == READABLE}
        self.assertEqual(readable, {"host.perimeter", "caddy.route"})
        # Not connected: in the setup list, with what it would let HQ see.
        for provider in ("adguard", "onepassword"):
            self.assertIn(CONNECTION_LABELS[provider], said)
            self.assertIn(CONNECTION_KINDS[provider].gives, said)
        # A label is the provider's own name, never one made from its id.
        self.assertNotRegex(response.content.decode(), r"\b(Onepassword|Adguard)\b")

    def test_a_second_ssh_connection_does_not_show_the_first_ones_readings(self):
        connection("ssh", "example-shared-host")
        ProviderInventory.objects.filter(kind="caddy.route").update(
            records=[{"connection_ref": "example-ssh", "domain": f"{n}.example.com"} for n in ("a", "b", "c")]
        )
        ProviderInventory.objects.filter(kind="host.perimeter").update(
            records=[{"record": "perimeter", "connection_ref": "example-ssh"}]
        )

        rows = self.rows(self.client.get(reverse("control_plane:connections")))

        def counted(ref):
            return {sight.kind: sight.records for sight in rows[ref].sight.sights if sight.records}

        self.assertEqual(counted("example-ssh"), {"host.perimeter": 1, "caddy.route": 3})
        self.assertEqual(counted("example-shared-host"), {})

    def test_can_do_lists_every_reading_of_the_provider(self):
        abilities, by_provider_names = _controller_contract()
        labels = {ability.name: ability.label for ability in abilities}

        response = self.client.get(reverse("control_plane:connections"))

        for name in by_provider_names["cloudflare_api"]:
            self.assertContains(response, escape(labels[name]))


class PartReasonTests(SimpleTestCase):
    def test_refusals_with_one_reason_are_one_line_naming_each_part_and_where(self):
        from hq.domains.control_plane.observations import ReadingPart
        from hq.domains.control_plane.reading_parts import RefusedPart

        from ..connections.credential_sight import PARTIAL, Sight

        upgrade = "Upgrade to GitHub Pro or make this repository public to enable this feature."
        scanning, rules = ReadingPart("scanning", "Code scanning alerts"), ReadingPart("rules", "Branch rules")
        parts = (
            *(
                RefusedPart(kind="example", part=part, refusal="", reason=upgrade, scope=f"example/{repository}")
                for repository in ("app", "site")
                for part in (scanning, rules)
            ),
            RefusedPart(kind="example", part=rules, refusal="", reason="GitHub timed out", scope="example/app"),
            RefusedPart(kind="example", part=scanning, refusal="", reason="the service answered 404", scope="example/web"),
        )  # fmt: skip

        sight = Sight(kind="example", label="Repository", source="reading", state=PARTIAL, parts=parts)

        self.assertEqual(
            sight.part_reasons,
            (
                f"Code scanning alerts, Branch rules not read on app, site: {upgrade.rstrip('.')}",
                "Branch rules not read on app: GitHub timed out",
                "Code scanning alerts not read on web: hidden from HQ's connection",
            ),
        )

    def test_the_readings_table_folds_the_reasons_under_a_row_that_counts_the_parts(self):
        from hq.domains.control_plane.observations import ReadingPart
        from hq.domains.control_plane.reading_parts import RefusedPart

        from ..connections.credential_sight import PARTIAL, Sight, Standing
        from ..hq_context.sight_part import HqSight

        scanning, rules = ReadingPart("scanning", "Code scanning alerts"), ReadingPart("rules", "Branch rules")
        reasons = {repository: f"GitHub 403 for /repos/example/{repository}/rules" for repository in ("app", "site")}
        parts = tuple(
            RefusedPart(kind="example", part=part, refusal="", reason=reason, scope=f"example/{repository}")
            for repository, reason in reasons.items()
            for part in (scanning, rules)
        )
        sight = Sight(kind="example", label="Repository", source="reading", state=PARTIAL, parts=parts)

        head, *folded = HqSight(groups=(("Example", (Standing.of(sight),)),)).table.groups[0].rows

        said = [line.text for cell in head.cells for line in cell.lines]
        self.assertIn("2 parts not read", said)
        self.assertFalse(any(reason in line for line in said for reason in reasons.values()))
        self.assertTrue(head.folds and head.cells[0].fold)
        self.assertEqual({row.folded for row in folded}, {head.folds})
        self.assertEqual([row.cells[0].text for row in folded], list(sight.part_reasons))

    def test_a_part_the_service_does_not_offer_is_a_quiet_fact_and_a_failed_part_is_not(self):
        from hq.domains.control_plane.observations import OBSERVATIONS
        from hq.domains.control_plane.provider_inventory import ProviderInventory

        from ..connections.credential_sight import PARTIAL, sight

        kind = next(kind for kind, spec in OBSERVATIONS.items() if spec.parts)
        stored = {
            "part": OBSERVATIONS[kind].parts[0].name,
            "reason": "off",
            "detail": "",
            "scope": "",
            "connection_ref": "",
        }

        def read(refusal):
            row = ProviderInventory(kind=kind, connected=True, reachable=True, records=[])
            row.refused_parts = [{**stored, "refusal": refusal}]
            return sight(kind, kind, "reading", row)

        quiet, failed = read("unoffered"), read("")
        self.assertEqual((quiet.state, failed.state), (READABLE, PARTIAL))
        # The part is still said, beside a reading that reads as it should.
        self.assertEqual(len(quiet.part_reasons), 1)

    def test_a_reading_nobody_has_asked_for_says_what_asks_and_is_owed_nothing(self):
        from ..connections.credential_sight import Sight, Standing
        from ..hq_context.sight_part import HqSight

        asked, owed = (
            Sight(kind=kind, label=kind, source="reading", state=NEVER_SWEPT)
            for kind in ("dns.reverse", "host.perimeter")
        )
        seen = HqSight(groups=(("Example", (Standing.of(asked), Standing.of(owed))),))

        self.assertEqual(asked.state_label, "Read when an address is looked up")
        self.assertEqual(owed.state_label, "Never read")
        self.assertEqual(seen.said, "1 never read")

    def test_a_bare_status_is_said_as_what_it_means_to_the_connection_that_read(self):
        from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
        from hq.domains.control_plane.observations import ReadingPart
        from hq.domains.control_plane.reading_parts import RefusedPart

        provider, label = next(iter(CONNECTION_LABELS.items()))
        part = ReadingPart("rules", "Branch rules", provider=provider)

        def said(reason: str) -> str:
            return RefusedPart(kind="example", part=part, refusal="", reason=reason, scope="example/app").said

        self.assertEqual(said("the service answered 404"), f"hidden from HQ's {label}")
        self.assertEqual(said("list rules: the service answered 403"), f"list rules: closed to HQ's {label}")
        self.assertEqual(said("the service answered 503"), "the service failed to answer; the next read tries again")
        for reason in ("Example timed out", "Example listed more than 10 pages", "Example 403 answer"):
            with self.subTest(reason):
                self.assertEqual(said(reason), reason)


class UnadoptedReaderTests(TestCase):
    """A reading only a playbook's run takes, while no adopted playbook takes it."""

    def test_a_reading_only_a_run_takes_says_when_no_adopted_playbook_reads_it(self):
        from hq.domains.control_plane.observations.host import HEALTH_KIND

        from ..connections.credential_sight import Sight, Standing
        from ..hq_context.sight_part import HqSight

        seen = Sight(kind=HEALTH_KIND, label="Host health", source="reading", state=NEVER_SWEPT)

        (row,) = HqSight(groups=(("Example", (Standing.of(seen),)),)).table.groups[0].rows

        (line,) = row.cells[0].lines
        self.assertEqual(line.text, "No adopted playbook reads it")
        self.assertEqual(line.url, reverse("control_plane:playbooks"))

    def test_a_reading_no_adopted_playbook_takes_points_at_the_waiting_scan_that_would(self):
        from hq.domains.control_plane.observations.host import HEALTH_KIND
        from hq.platform.core import seeds
        from hq.platform.core.example_estate.testing import throwaway_media

        from ..automation_adoption import catch_up, scan_result
        from ..automation_sources import entry_url
        from ..hq_context.sight_part import reading_anchor, sight
        from ..labels import short_commit

        with throwaway_media(), seeds.built("reading-awaits-adoption"):
            catch_up()
            anchor = reading_anchor(HEALTH_KIND)
            (row,) = (row for group in sight().table.groups for row in group.rows if anchor in (row.id, row.folds))
            waiting = scan_result()

            (line,) = row.cells[0].lines
            self.assertIn(short_commit(waiting.revision), line.text)
            self.assertEqual(line.url, entry_url(waiting))
