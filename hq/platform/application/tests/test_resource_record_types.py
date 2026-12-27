"""Each resource types every read it serves, and each answer is of its type.

A list's page is the type its reader is annotated with, its whole items its
item type and a read of one its record, each closed, so a key an answer holds
that its type does not name fails here as much as one the type requires and
the answer lacks. A read of one whose type is its list's answers its row, and
one of a record HQ does not hold says so. The answers are read on the `standard` data set,
as JSON leaves HQ.
"""

import json
from datetime import timedelta
from typing import Any, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.test import SimpleTestCase, TestCase, override_settings, tag
from django.utils import timezone
from jsonschema import Draft202012Validator

from hq.domains.calendars.models import Entry
from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.automation_adoption import catch_up
from hq.platform.application.domains import extension_domains, resources_of
from hq.platform.application.field_masks import WHOLE_RECORD
from hq.platform.application.integration_specs import ListRead, ResourceSpec, answer_type
from hq.platform.application.integration_validation import validate_resource_spec
from hq.platform.application.json_schemas import json_schema
from hq.platform.application.projection import page_of
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.resources import get_resource, list_resource, resource_registry
from hq.platform.application.security import Capability, Principal
from hq.platform.core import seeds
from hq.platform.core.example_estate.names import HQ_SOURCE
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.mcp.tests.registry import registry_patched

READER = Principal("example-reader", "api", frozenset(Capability))
# What a list narrows by where its default answers nothing.
QUERIES = {"search": {"query": "example"}}
# Distinctive enough that finding it in a refusal can only mean it was repeated.
SENT = "sent-by-the-caller-7f3a"
# A well-formed identifier no record has, where a kind takes more than a word or a number.
UNHELD = {
    "containers": f"{SENT}:{SENT}",
    "upgrades": f"{SENT}:{SENT}",
    "domains": f"{SENT}.example",
    "relationships": f"machine:{SENT}",
    "services": f"not a host {SENT}",
    "service.paths": f"not a host {SENT}",
}


class _ExampleNote(TypedDict):
    slug: str
    title: str


def _notes(*, limit: int = 50) -> ResourceCollection:
    return page_of([])


def _validator(kind: Any) -> Draft202012Validator:
    return Draft202012Validator(json_schema(kind, mode="serialization") | {"additionalProperties": False})


def _sent(value: Any) -> Any:
    """``value`` as the API sends it."""

    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def _host_resources() -> dict[str, ResourceSpec]:
    """The registry's resources less those an installed extension provides."""

    provided = {name for domain in extension_domains() for name in resources_of(domain.id)}
    return {name: spec for name, spec in resource_registry().items() if name not in provided}


def _spec(item: type = dict, fields: tuple[str, ...] = (), **types: Any) -> ResourceSpec:
    listing = ListRead(_notes, item=item, fields=fields)
    return ResourceSpec("example.notes", "Notes", "Example notes.", "example.read", listing=listing, **types)


# HQ's releases are those of the repository its build names.
@tag("walk")
@override_settings(SEVERINO_HQ_SOURCE=HQ_SOURCE)
class RecordTypeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def test_each_answer_is_of_its_resources_type(self):
        # Read past the doors, which each read the playbooks adopted now as they serve a call.
        catch_up()
        registry = _host_resources()
        identifiers: dict[str, list[Any]] = {}
        rows: dict[tuple[str, Any], Any] = {}
        for name, spec in registry.items():
            if not spec.listing:
                continue
            page = list_resource(name, QUERIES.get(name, {}), principal=READER, fields=[WHOLE_RECORD])
            whole = page["items"]
            with self.subTest(resource=name):
                self._page_is_described(spec.listing, _sent(page))
            declared = _validator(spec.listing.item)
            for item in whole:
                with self.subTest(resource=name, item=item.get(spec.identifier or "")):
                    declared.validate(_sent(item))
            if spec.identifier:
                identifiers[name] = [item[spec.identifier] for item in whole[:3] if spec.identifier in item]
                if spec.detail and answer_type(spec.detail.reader) is spec.listing.item:
                    rows |= {(name, item[spec.identifier]): _sent(item) for item in whole[:3]}
        # The reads of one no list holds, by what names their records elsewhere.
        identifiers["relationships"] = [
            f"machine:{identifiers['machines'][0]}",
            f"zone:{identifiers['domains'][0]}",
        ]
        identifiers["service.paths"] = identifiers["services"][:2]
        # A run lists among the work, by the id a read of one takes.
        identifiers["runs"] = [
            item["id"]
            for item in list_resource("work", {}, principal=READER, fields=[WHOLE_RECORD])["items"]
            if item["source"] == "run"
        ][:3]
        # The agenda lists every source's events; a read of one is of your own.
        identifiers["calendar"] = [str(uid) for uid in Entry.objects.values_list("uid", flat=True)[:3]]
        # A held request is read by its asker alone, so the reader asks one.
        held = ApprovalRequest.objects.create(
            capability="project.create",
            payload={"name": "Held"},
            content_fingerprint="0" * 64,
            requested_actor=READER.actor,
            requested_interface=READER.interface,
            requested_person_key=READER.person_key,
            expires_at=timezone.now() + timedelta(days=1),
        )
        identifiers["approvals"] = [str(held.pk)]
        read: set[str] = set()
        for name, spec in registry.items():
            if not spec.detail:
                continue
            record = _validator(answer_type(spec.detail.reader))
            for identifier in identifiers.get(name, ()):
                with self.subTest(resource=name, identifier=identifier):
                    found = _sent(get_resource(name, identifier, principal=READER))
                    record.validate(found)
                    self.assertEqual(found, rows.get((name, identifier), found), "it reads as its list's row")
                    read.add(name)
            unheld = UNHELD.get(name, SENT if spec.identifier_type is str else 7_340_219)
            with self.subTest(resource=name, identifier=unheld):
                with self.assertRaises(RecordNotFound) as refused:
                    get_resource(name, unheld, principal=READER)
                self.assertNotIn(SENT, str(refused.exception))
                self.assertNotIn(str(unheld), str(refused.exception))
        self.assertTrue(rows)
        # Each read of one was checked on a real record, so none passes unread.
        self.assertEqual(read, {name for name, spec in registry.items() if spec.detail})

    def _page_is_described(self, read: ListRead, page: dict[str, Any]) -> None:
        if read.totals is not None:
            _validator(answer_type(read.totals)).validate(page.pop("totals"))
        _validator(answer_type(read.reader) or ResourceCollection).validate(page)


class RecordTypeContractTests(SimpleTestCase):
    def test_a_list_answers_no_key_its_page_type_does_not_name(self):
        def counted(*, limit: int = 50) -> ResourceCollection:
            return {**page_of([]), "waiting": 2}  # type: ignore[typeddict-unknown-key]

        listing = ListRead(counted, item=_ExampleNote)
        spec = ResourceSpec("example.notes", "Notes", "Example notes.", Capability.READ, listing=listing)
        with (
            registry_patched({spec.name: spec}),
            self.assertRaisesMessage(RuntimeError, "waiting"),
        ):
            list_resource(spec.name, principal=READER)

    def test_a_type_that_is_no_typed_dict_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            validate_resource_spec(_spec(dict))

    def test_fields_its_item_does_not_declare_are_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            validate_resource_spec(_spec(_ExampleNote, ("body",)))
