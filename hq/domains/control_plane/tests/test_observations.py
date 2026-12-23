"""The reading contract: only what a kind's record names is stored, and a sweep takes on what it may."""

import re
from collections.abc import Iterator
from typing import Any
from unittest import mock

from django.test import SimpleTestCase, TestCase

from hq.domains.control_plane.bridge_registry import swept_kinds
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations import OBSERVATIONS, ObservationRecord, Stamp
from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND, UNREADABLE_WORD
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import record_type
from hq.platform.application import adoption, zones
from hq.platform.application.inventory import record_inventory
from hq.platform.application.public_registry import READERS
from hq.platform.application.read_requests import forced_kinds
from hq.platform.application.record_errors import PolicyError
from hq.platform.application.security import cli_principal
from hq.platform.core.testing import managing_everything

_STAMP_NAME = re.compile(r"_at\b|stamp|created|updated|expires|last_seen|modified|_date|date_")


class Stamped(ObservationRecord):
    seen_at: Stamp = None


def _records(base: type[ObservationRecord]) -> Iterator[type[ObservationRecord]]:
    for record in base.__subclasses__():
        yield record
        yield from _records(record)


def _objects(schema: Any) -> Iterator[dict[str, Any]]:
    """Each object whose members the core schema names, itself included."""

    if isinstance(schema, dict):
        if schema.get("type") in ("model", "typed-dict"):
            yield schema
        for name, node in schema.items():
            if name not in {"cls", "metadata", "serialization"}:
                yield from _objects(node)
    elif isinstance(schema, list | tuple):
        for node in schema:
            yield from _objects(node)


class RecordTests(SimpleTestCase):
    def test_a_member_the_schema_does_not_name_is_dropped_at_every_depth(self):
        """A provider's answer may hold a credential no reader asked for."""

        for kind in swept_kinds():
            with self.subTest(kind=kind):
                objects = list(_objects(record_type(kind).__pydantic_core_schema__))
                self.assertTrue(objects)
                kept = [
                    each["cls"]
                    for each in objects
                    if each.get("config", {}).get("extra_fields_behavior", "ignore") != "ignore"
                ]
                self.assertEqual(kept, [])

    def test_a_stamp_is_stored_in_utc_and_what_names_no_instant_as_none(self):
        kept, refused = Stamped.clean(
            [
                {"seen_at": said}
                for said in ("2026-10-22T09:36:47-04:00", "2026-10-22 13:36:47", "soon", "0001-01-01T00:00:00Z")
            ]
        )

        self.assertEqual([record["seen_at"] for record in kept], ["2026-10-22T13:36:47+00:00"] * 2 + [""] * 2)
        self.assertEqual(refused, 0)

    def test_no_record_holds_a_stamp_as_bare_text(self):
        for record in _records(ObservationRecord):
            for name, field in record.model_fields.items():
                if _STAMP_NAME.search(name):
                    with self.subTest(record=record.__qualname__, field=name):
                        self.assertFalse(field.annotation is str and not field.metadata, "type it Stamp")

    def test_a_renderers_word_that_is_not_one_short_word_is_never_stored_as_what_it_said(self):
        status = {
            "last_attempt": {"at": "2026-01-01T00:00:00.123456789Z", "failure": "the token was refused by Connect"},
            "connect": {
                "version": "1.8.1 (example build)",
                "dependencies": [{"service": "sync", "status": "TOKEN NEEDED\nnow"}],
            },
        }

        (kept,), _ = OBSERVATIONS[RENDER_STATUS_KIND].record.clean(
            [{"renderer": "example", "state": "read", "status": status}]
        )

        self.assertEqual(
            kept["status"],
            {
                # A host's instant in nanoseconds is kept to the microsecond.
                "last_attempt": {"at": "2026-01-01T00:00:00.123456+00:00", "failure": UNREADABLE_WORD},
                "connect": {
                    "version": UNREADABLE_WORD,
                    "dependencies": [{"service": "sync", "status": UNREADABLE_WORD}],
                },
            },
        )


class ReadOnTheClockTests(SimpleTestCase):
    def test_every_reading_hq_takes_itself_has_a_reader(self):
        scheduled = {kind for kind, spec in OBSERVATIONS.items() if spec.read_by == "hq" and not spec.on_open}

        self.assertEqual(set(READERS), scheduled)

    def test_asking_for_one_kind_of_a_repositorys_pass_asks_for_all_of_them(self):
        """They are read in one pass, so one asked for alone comes back without
        the others it was read beside."""

        together = ("github.open_pull_request", "github.repository", "github.workflow_run")
        for kind in together:
            with self.subTest(kind=kind):
                self.assertEqual(forced_kinds("", kind), together)


class SweepTests(TestCase):
    KIND = "host.perimeter"

    def sweep(self, *records, **said):
        record_inventory({self.KIND: {"ok": True, "records": list(records), **said}})
        return ProviderInventory.objects.get(kind=self.KIND)

    def test_records_that_do_not_fit_are_counted_and_the_rest_are_kept(self):
        fits = {"record": "perimeter", "connection_ref": "example-edge", "answered_publicly": [443]}

        stored = self.sweep(fits, {"record": "perimeter"}, "not a record")

        self.assertEqual([record["answered_publicly"] for record in stored.records], [[443]])
        self.assertIn("2 records did not match", stored.error)

    def test_a_reading_with_no_connection_is_stored_as_that_and_a_removed_kinds_goes(self):
        ProviderInventory.objects.create(kind="example.removed", records=[])

        stored = self.sweep(unconnected=True)

        self.assertFalse(stored.connected)
        self.assertTrue(stored.reachable)
        self.assertFalse(ProviderInventory.objects.filter(kind="example.removed").exists())


class RefusedAdoptionTests(TestCase):
    """What policy refuses is logged and left alone, and the rest are taken on."""

    REFUSAL = PolicyError("Public DNS is switched off here.")

    def test_a_refused_record_is_left_and_the_rest_are_adopted(self):
        managing_everything()
        kind = "adguard.rewrite"
        domains = ("app.example.com", "tool.example.com")
        records = [{"domain": domain, "answer": "192.0.2.10", "enabled": True} for domain in domains]
        record_inventory({kind: {"ok": True, "records": records}})
        take_on = adoption.take_on

        def refusing(item, *, principal, enabled):
            if item.hostnames == ("app.example.com",):
                raise self.REFUSAL
            return take_on(item, principal=principal, enabled=enabled)

        with (
            mock.patch.object(adoption, "take_on", refusing),
            self.assertLogs("severino.adoption", "WARNING") as logged,
        ):
            adoption.adopt_discovered(kind, principal=cli_principal())

        self.assertEqual([resource.spec["domain"] for resource in ManagedResource.objects.all()], ["tool.example.com"])
        self.assertRegex(logged.output[0], f"app.example.com.*{self.REFUSAL}")

    def test_a_zone_whose_records_are_refused_adopts_none(self):
        zone = mock.Mock(zone="example.com", managed=True, adoptable=True)
        with (
            mock.patch.object(zones, "zone_catalog", return_value=(zone,)),
            mock.patch.object(zones, "adopt_zone_records", side_effect=self.REFUSAL),
            self.assertLogs("severino.zones", "WARNING") as logged,
        ):
            self.assertEqual(zones.adopt_discovered_records(principal=cli_principal()), {"ok": True, "adopted": []})

        self.assertRegex(logged.output[0], f"example.com.*{self.REFUSAL}")
