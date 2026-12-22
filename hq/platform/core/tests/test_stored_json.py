"""A stored value its declared shape refuses is named by the check the release rehearsal runs."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.playbook_models import AdoptedCatalog
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.stored_json import refusals


def _checked() -> tuple[str, bool]:
    """What the check says of this database, and whether it refused anything."""

    out = StringIO()
    try:
        call_command("stored_json", stdout=out)
    except CommandError:
        return out.getvalue(), True
    return out.getvalue(), False


class StoredValuesTests(TestCase):
    def test_a_catalog_stored_with_fields_its_shape_retired_is_refused_by_name(self):
        with throwaway_media(), seeds.built("standard"):
            catalog = AdoptedCatalog.objects.order_by("-id").first()
            self.assertIsNotNone(catalog)
            stored = [{**procedure, "compose_updates": True, "compose_images": []} for procedure in catalog.procedures]
            AdoptedCatalog.objects.filter(pk=catalog.pk).update(procedures=stored)

            said, refused = _checked()

        self.assertTrue(refused)
        (line,) = [line for line in said.splitlines() if f"/{catalog.pk}/" in line]
        self.assertIn(AdoptedCatalog._meta.db_table, line)
        self.assertIn(f"{AdoptedCatalog._meta.label}.procedures", line)
        self.assertIn("compose_updates", line)

    def test_a_swept_record_holding_its_reconciles_report_is_refused_by_name(self):
        with throwaway_media(), seeds.built("standard"):
            proxy = ManagedResource.objects.filter(kind="npm.proxy_host").first()
            self.assertIsNotNone(proxy)
            reported = {"domain_names": proxy.spec["domain_names"], "forward": "http://192.0.2.10:80"}
            ManagedResource.objects.filter(pk=proxy.pk).update(status=reported)

            said, refused = _checked()

        self.assertTrue(refused)
        (line,) = [line for line in said.splitlines() if f"/{proxy.pk}/" in line]
        self.assertIn(f"{ManagedResource._meta.label}.status", line)

    def test_a_status_its_kind_s_reported_type_refuses_is_refused(self):
        typed = {
            kind: provider.status_type for kind, provider in PROVIDERS.items() if getattr(provider, "status_type", None)
        }
        self.assertTrue(typed, "No kind declares the type its apply reports.")
        for kind, status_type in typed.items():
            with self.subTest(kind):
                # What an encoder that writes an empty list as null reports.
                held = dict.fromkeys(status_type.model_fields)
                resource = ManagedResource.objects.create(
                    key=f"example-{kind.replace('.', '-')}", kind=kind, status=held
                )

                refused = [found for found in refusals() if found.row == str(resource.pk) and found.field == "status"]

                self.assertTrue(refused)
