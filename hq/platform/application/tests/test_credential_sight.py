"""What each credential can see, what it is missing and the command that mints it, derived from the registries."""

import re
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.attribution import unattributed_kinds
from hq.domains.control_plane.connection_kinds import LOGS_IN, connection_kinds
from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord, ObservationSpec, ReadingPart
from hq.domains.control_plane.observations.contract import registry
from hq.domains.control_plane.permissions import Cloudflare
from hq.domains.control_plane.provider_adapters.contracts import CREDENTIAL_REFUSAL, PERMISSION_REFUSAL, REFUSALS
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import PROVIDERS, reads_with
from hq.domains.control_plane.reading_parts import RefusedPart
from hq.platform.application.inventory_testing import store
from hq.platform.application.markup_testing import with_class
from hq.platform.core.testing import connection, operator
from tests.mise_tasks import body, mise_tasks

from ..connections.credential_mint import projection_field
from ..connections.credential_sight import (
    NEVER_SWEPT,
    NOT_CONNECTED,
    PARTIAL,
    READABLE,
    REFUSED,
    UNREADABLE,
    Sight,
    credential_sight,
    sight,
    sight as kind_sight,
    sight_by_connection,
)
from ..connections.lifecycle import Lifecycle, connection_standings
from ..inventory import record_inventory
from ..report_testing import report_connections

CLOUDFLARE = "cloudflare_api"


class ExampleRecord(ObservationRecord):
    record: str
    connection_ref: str = ""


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
        reads_with.cache_clear()
        try:
            yield
        finally:
            reads_with.cache_clear()


class CredentialSightTests(TestCase):
    def test_a_reading_stands_as_its_last_sweep_left_it(self):
        now = timezone.now()
        refused = {"reachable": False, "refusal": PERMISSION_REFUSAL, "error": "Authentication error"}
        records = [{"record": name, "connection_ref": "edge"} for name in ("a", "b")]
        cases = (
            ("never read", None, NEVER_SWEPT, 0),
            ("no connection", {"records": [], "connected": False}, NOT_CONNECTED, 0),
            ("read", {"records": records}, READABLE, 2),
            ("one permission refused", refused, REFUSED, 0),
            ("failed", {"reachable": False, "error": "TimeoutError."}, UNREADABLE, 0),
        )
        for case, stored, state, count in cases:
            with self.subTest(case), with_example():
                ProviderInventory.objects.all().delete()
                if stored is not None:
                    ProviderInventory.objects.create(kind=EXAMPLE.kind, observed_at=now, **stored)
                (provider,) = [each for each in credential_sight() if each.provider == EXAMPLE.provider]
                (sight,) = [each for each in provider.sights if each.kind == EXAMPLE.kind]

                self.assertEqual((sight.state, sight.records), (state, count))
                self.assertEqual(provider.credential_refusal, "")
                # Only a refused permission is one to grant.
                self.assertEqual(EXAMPLE.requires[0] in sight.remedy, stored is refused)
                self.assertEqual(bool(sight.remedy), stored is refused)

    def test_a_refused_credential_is_said_once_until_a_read_succeeds_and_names_no_permission(self):
        said = ("Cloudflare refused HQ's credential", "Cannot use the access token from location: 192.0.2.1")
        kinds = [
            kind for kind, spec in OBSERVATIONS.items() if (spec.provider, spec.read_by) == (CLOUDFLARE, "controller")
        ]
        refused = {"ok": False, "records": [], "error": said[0], "detail": said[1], "refusal": CREDENTIAL_REFUSAL}
        record_inventory({kind: dict(refused) for kind in kinds})

        (provider,) = [each for each in credential_sight() if each.provider == CLOUDFLARE]
        self.assertEqual((provider.credential_refusal, provider.credential_refusal_detail), said)
        readings = [sight for sight in provider.sights if sight.kind in kinds]
        self.assertEqual({(each.state, each.remedy, each.error) for each in readings}, {(REFUSED, "", "")})

        record_inventory({kinds[0]: {"ok": True, "records": []}})
        self.assertEqual(ProviderInventory.objects.get(kind=kinds[0]).refusal, "")

    def test_each_connection_counts_only_what_was_read_through_it(self):
        self.assertEqual(sight_by_connection(), {})
        connection("ssh", "edge")
        connection("ssh", "shared-host")
        store("host.perimeter", {"record": "perimeter", "connection_ref": "edge"})
        store("caddy.route", *[{"connection_ref": "edge", "domain": f"{n}.example.com"} for n in "abc"])

        connected = sight_by_connection()

        counted = {
            ref: {sight.kind: sight.records for sight in found.sights if sight.records}
            for ref, found in connected.items()
        }
        self.assertEqual(counted, {"edge": {"host.perimeter": 1, "caddy.route": 3}, "shared-host": {}})

    def test_a_failed_read_is_laid_only_on_the_connection_that_refused_it(self):
        for provider, ref in (("ssh", "edge"), ("ssh", "shared-host"), ("portainer", "containers")):
            connection(provider, ref)
        kinds = ("host.perimeter", "caddy.route", "host.edge_reboot")

        def states(kinds, *refused):
            parts = [
                {"part": "", "scope": "", "connection_ref": ref, "refusal": refusal, "reason": reason}
                for ref, refusal, reason in refused
            ]
            (_ref, refusal, reason), *_others = refused
            report = {
                "ok": False,
                "records": [],
                "error": reason,
                "refusal": refusal if refusal in REFUSALS else "",
                "refused_parts": parts,
            }
            record_inventory(dict.fromkeys(kinds, report))
            return {ref: state for (_controller, ref), state in connection_standings().items()}

        good = Lifecycle.REACHABLE
        for kind in kinds:
            store(kind)
        # The port test failed because the containers could not be listed.
        self.assertEqual(
            states(kinds[:1], ("containers", "network", "unreachable")),
            {"edge": good, "shared-host": good, "containers": good},
        )
        # A host that refuses its login refuses no other host's.
        self.assertEqual(
            states(kinds, ("edge", CREDENTIAL_REFUSAL, "refused")),
            {"edge": Lifecycle.REVOKED, "shared-host": good, "containers": good},
        )
        # Two that fail for reasons of their own each say theirs.
        self.assertEqual(
            states(kinds, ("edge", CREDENTIAL_REFUSAL, "refused"), ("shared-host", "network", "unreachable")),
            {"edge": Lifecycle.REVOKED, "shared-host": Lifecycle.READ_FAILED, "containers": good},
        )

    def test_a_server_read_beside_another_says_why_it_was_not_and_stays_connected(self):
        connection("ssh", "edge")
        connection("ssh", "added")
        stopped = {"part": "", "scope": "", "connection_ref": "added", "refusal": "", "reason": "Caddy is not running"}
        store("caddy.route", {"connection_ref": "edge", "domain": "a.example.com"})
        ProviderInventory.objects.filter(kind="caddy.route").update(refused_parts=[{**stopped, "detail": ""}])

        (seen,) = (each for each in sight_by_connection()["added"].sights if each.kind == "caddy.route")

        self.assertEqual(seen.part_reasons, ("Proxy host not read: Caddy is not running",))
        self.assertEqual(connection_standings()["example-controller", "added"], Lifecycle.REACHABLE)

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
            # Never stated, it is owed no reading until that scan is adopted, so it counts as none missed.
            self.assertEqual(kind_sight(HEALTH_KIND, "", "", None).state, NOT_CONNECTED)

    def test_the_connections_page_offers_the_command_that_mints_a_refused_credential_and_no_secret(self):
        secret = "sekret-value-that-must-not-appear"
        operator(self.client)
        for kind, spec in OBSERVATIONS.items():
            if spec.provider == CLOUDFLARE:
                stored = {"reachable": False, "refusal": CREDENTIAL_REFUSAL, "error": "Authentication error"}
                if kind == "cloudflare.alert":
                    # The one it still reads names the account to mint for.
                    stored = {"records": [{"id": "example-alert", "account_id": "0123abcd"}]}
                ProviderInventory.objects.create(kind=kind, observed_at=timezone.now(), **stored)
        report_connections(
            [
                {
                    "connection_ref": "example-api",
                    "provider": CLOUDFLARE,
                    "store": {
                        "vault": "Example Vault",
                        "item": "exampleitem01",
                        "bootstrap": "op://Operator Vault/Cloudflare bootstrap",
                        "API_TOKEN": secret,
                    },
                    "expires_at": (timezone.now() + timedelta(days=5)).isoformat(),
                }
            ],
            controller_id="example-controller",
        )

        response = self.client.get(reverse("control_plane:connections"))

        commands = "\n".join(block.text for block in with_class(response, "operator-command"))
        self.assertIn("--account 0123abcd", commands)
        self.assertIn("op://Example Vault/exampleitem01/credential", commands)
        self.assertNotContains(response, secret)


class AttributionTests(SimpleTestCase):
    def test_a_per_connection_kind_that_names_no_connection_is_refused(self):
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


@tag("source")
class MinterTaskTests(SimpleTestCase):
    """Each minter against the task that mints it: the command HQ prints runs as printed."""

    def test_every_minter_matches_its_task(self):
        tasks = mise_tasks()
        source = (Path(settings.BASE_DIR) / "tools" / "credentials.py").read_text()
        minters = {provider: kind.minter for provider, kind in connection_kinds().items() if kind.minter}
        self.assertTrue(minters)
        for provider, minter in minters.items():
            with self.subTest(provider=provider):
                flags = set(re.findall(r'^#USAGE flag "(--[a-z-]+)', body(tasks[minter.task]), flags=re.MULTILINE))
                for flag, variable in minter.stores:
                    self.assertIn(flag, flags)
                    projection_field(provider, variable)
                for name, variable in minter.bootstrap:
                    self.assertIn(f'"{name}"', source)
                    projection_field(provider, variable)
                if minter.account_flag:
                    self.assertIn(minter.account_flag, flags)
                self.assertIn("--manages", flags)
                self.assertTrue(credential_permissions(provider, manages=False))

    def test_a_connection_that_only_reads_is_asked_for_no_write_and_loses_no_read(self):
        for provider, kind in connection_kinds().items():
            if kind.credential != "scoped":
                continue
            with self.subTest(provider=provider):
                asked = credential_permissions(provider, manages=False)
                self.assertEqual([name for name in asked if not name.reads(name.api)], [])
                held = {name.api for name in asked}
                managing = credential_permissions(provider, manages=True)
                self.assertEqual([name for name in managing if name.reads(name.api) and not name.held(held)], [])


class PartReasonTests(SimpleTestCase):
    def test_refusals_with_one_reason_are_one_line_naming_each_part_and_where(self):
        upgrade = "Upgrade to GitHub Pro or make this repository public to enable this feature."
        scanning, rules = ReadingPart("scanning", "Code scanning alerts"), ReadingPart("rules", "Branch rules")
        refusals = (
            *((part, upgrade, repository) for repository in ("app", "site") for part in (scanning, rules)),
            (rules, "GitHub timed out", "app"),
        )
        parts = tuple(
            RefusedPart(kind="example", part=part, refusal="", reason=reason, scope=f"example/{repository}")
            for part, reason, repository in refusals
        )

        found = Sight(kind="example", label="Repository", source="reading", state=PARTIAL, parts=parts)

        self.assertEqual(
            found.part_reasons,
            (
                f"Code scanning alerts, Branch rules not read on app, site: {upgrade.rstrip('.')}",
                "Branch rules not read on app: GitHub timed out",
            ),
        )

    def test_a_part_the_service_does_not_offer_is_a_quiet_fact_and_a_failed_part_is_not(self):
        kind = next(kind for kind, spec in OBSERVATIONS.items() if spec.parts)
        part = {"part": OBSERVATIONS[kind].parts[0].name, "reason": "off"}

        def read(refusal):
            row = ProviderInventory(kind=kind, connected=True, reachable=True, records=[])
            row.refused_parts = [{**part, "detail": "", "scope": "", "connection_ref": "", "refusal": refusal}]
            return sight(kind, kind, "reading", row)

        quiet, failed = read("unoffered"), read("")
        self.assertEqual((quiet.state, failed.state), (READABLE, PARTIAL))
        # The part is still said, beside a reading that reads as it should.
        self.assertEqual(len(quiet.part_reasons), 1)
