"""The one-time import: validated whole, applied whole, audited per record."""

import json
from collections import Counter
from decimal import Decimal

from django.test import TestCase

from hq.domains.assets.models import Asset
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.projects.models import Project
from hq.platform.core.models import AuditLog

from ..capabilities import command_spec, execute_capability
from ..registry_import import MAX_IMPORT_RECORDS
from ..report_testing import bridged
from ..security import cli_principal

DOCUMENT = {
    "projects": [
        {
            "slug": "example-site",
            "name": "Example site",
            "status": "active",
            "public_url": "https://www.example.com",
        },
        {"slug": "example-tool", "name": "Example tool"},
    ],
    "assets": [
        {
            "slug": "example-server",
            "item_name": "Example server",
            "total_cost": "420.00",
            "purchase_date": "2026-01-15",
            "related_projects": ["example-site"],
        }
    ],
}


def run(document=DOCUMENT, *, principal=None, check_only=False):
    return execute_capability(
        "hq.import",
        {**document, "check_only": check_only},
        principal=principal or cli_principal(),
    )


def imported_events():
    return AuditLog.objects.filter(action=AuditLog.Action.IMPORTED)


class ImportTests(TestCase):
    def test_a_document_is_checked_then_imported_then_changes_nothing_and_each_import_is_audited(self):
        checked = run(check_only=True)
        self.assertEqual((checked["ok"], checked["summary"]["created"]), (True, 3), checked)
        self.assertFalse(Project.objects.exists() or AuditLog.objects.exists())

        result = run()

        self.assertEqual((result["ok"], result["summary"]["created"]), (True, 3), result)
        asset = Asset.objects.get(slug="example-server")
        self.assertEqual(asset.total_cost, Decimal("420.00"))
        self.assertEqual(list(asset.related_projects.values_list("slug", flat=True)), ["example-site"])
        self.assertEqual(
            Counter(imported_events().values_list("object_type", flat=True)), {"Project": 2, "Asset": 1, "Registry": 1}
        )
        stored = list(Project.objects.order_by("slug").values())

        repeated = run()

        self.assertEqual(repeated["summary"], {"created": 0, "updated": 0, "unchanged": 3, "kept": 0})
        self.assertEqual(list(Project.objects.order_by("slug").values()), stored)
        self.assertEqual(imported_events().count(), 8)

    def test_a_field_left_out_keeps_its_stored_value(self):
        run()

        run({"projects": [{"slug": "example-tool", "name": "Example tool", "notes": "kept"}]})
        run({"projects": [{"slug": "example-tool", "status": "paused"}]})

        project = Project.objects.get(slug="example-tool")
        self.assertEqual(project.notes, "kept")
        self.assertEqual(project.status, "paused")


class ValidationTests(TestCase):
    def assert_refused(self, document, *fragments):
        result = run(document)
        self.assertFalse(result["ok"], result)
        text = json.dumps(result["error"]["details"])
        for fragment in fragments:
            self.assertIn(fragment, text)
        self.assertFalse(Project.objects.exists())
        self.assertFalse(Asset.objects.exists())
        self.assertFalse(imported_events().exists())
        return result

    def test_every_problem_is_reported_at_once(self):
        shape = self.assert_refused({"projects": [{"name": "A"}, {"slug": "b", "name": "B", "hostname": "nope"}]})
        self.assertEqual(len(shape["error"]["details"]), 2)
        content = self.assert_refused(
            {"projects": [{"slug": "a", "name": "A", "status": "nope"}, {"slug": "b", "name": "B", "category": "nope"}]}
        )
        self.assertEqual(len(content["error"]["details"]), 2)

    def test_a_refusal_names_its_cause_and_answers_the_code_of_what_it_depends_on(self):
        twice = {"projects": [{"slug": "twice", "name": "A"}, {"slug": "twice", "name": "B"}]}
        nowhere = {"slug": "example", "item_name": "A", "related_projects": ["nowhere"]}
        for document, code, said in (
            # A record no document may hold, whatever HQ stores.
            (twice, "invalid_input", "appears twice"),
            # A record naming one HQ does not have.
            ({"assets": [nowhere]}, "not_found", "nowhere"),
            # A new record lacking what creating one needs.
            ({"assets": [{"slug": "example"}]}, "precondition", ""),
            # The first cause any record holds, in that order.
            ({**twice, "assets": [nowhere]}, "invalid_input", "nowhere"),
            ({"assets": [nowhere, {"slug": "new"}]}, "not_found", "nowhere"),
        ):
            with self.subTest(code=code, document=document):
                self.assertEqual(self.assert_refused(document, said)["error"]["code"], code)

    def test_the_record_limit_is_enforced(self):
        document = {"projects": [{"slug": f"p-{index}", "name": "P"} for index in range(MAX_IMPORT_RECORDS + 1)]}
        self.assert_refused(document, "the limit is")

    def test_a_record_refused_while_writing_rolls_back_every_record(self):
        """Model validation passes a record that the use case then refuses."""

        from unittest import mock

        from hq.domains.assets import services as assets

        from ..record_errors import RecordNotFound

        with mock.patch.object(assets, "save_asset", side_effect=RecordNotFound("refused while writing")):
            result = run()

        self.assertFalse(result["ok"])
        self.assertIn("refused while writing", json.dumps(result["error"]["details"]))
        self.assertFalse(Project.objects.exists())
        self.assertFalse(imported_events().exists())


class DerivedFieldTests(TestCase):
    def test_a_stored_public_url_that_differs_is_kept_and_reported(self):
        Project.objects.create(slug="example-site", name="Example site", public_url="https://pages.example.com")

        result = run()

        self.assertTrue(result["ok"], result)
        site = next(item for item in result["projects"] if item["slug"] == "example-site")
        self.assertEqual(
            site["kept"],
            [
                {
                    "field": "public_url",
                    "kept": "https://pages.example.com",
                    "offered": "https://www.example.com",
                }
            ],
        )
        self.assertEqual(Project.objects.get(slug="example-site").public_url, "https://pages.example.com")
        self.assertEqual(result["summary"]["kept"], 1)


class CapabilityGateTests(TestCase):
    def test_it_requires_what_creating_both_requires(self):
        spec = command_spec("hq.import")
        creates = set(command_spec("project.create").required_capabilities) | set(
            command_spec("asset.create").required_capabilities
        )

        self.assertEqual(set(spec.required_capabilities), creates)


class RepositorySweepTests(TestCase):
    def test_a_second_sweep_of_the_repositories_the_app_reads_changes_no_project(self):
        """Every repository the GitHub App reads becomes a project when a sweep records it."""

        Project.objects.create(name="Beta", slug="beta")
        records = [
            {"connection_ref": "example-github", "url": f"https://github.com/{name}", "repository": name}
            for name in ("example/alpha", "example/beta")
        ]
        stored = []
        for _ in range(2):
            bridged("inventory", {REPOSITORY_KIND: {"ok": True, "records": records}}, controller_id="controller")
            stored.append(dict(Project.objects.values_list("slug", "updated_at")))

        self.assertEqual(set(stored[0]), {"alpha", "beta"})
        self.assertEqual(*stored)
