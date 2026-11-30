"""A list read sends each item as its kind lists it: the fields declared once
on its ResourceSpec, the whole record a detail read or ``fields`` away."""

from typing import TypedDict
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.application.projection import page_of
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..integration_specs import ListRead
from ..integrations import held_graph
from ..plugin_testing import offering
from ..resources import (
    EmptyQuery,
    ResourceSpec,
    get_resource,
    list_resource,
    resource_registry,
)
from ..security import Principal, operator_capabilities

OPERATOR = Principal("example-operator", "test", operator_capabilities())


def _declaring():
    return {name: spec for name, spec in resource_registry().items() if spec.listing}


class ListFieldTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The example estate, so each kind's list has items whose fields are read.
        with throwaway_media(), seeds.built("standard"):
            pass

    # Held still, so a standing's age (``asks.Standing.seconds``) reads the same in both reads.
    @mock.patch("hq.platform.application.derivations._wall", return_value=timezone.now())
    @mock.patch("django.utils.timezone.now", return_value=timezone.now())
    def test_a_star_keeps_every_field(self, _now, _wall):
        for name, spec in _declaring().items():
            page = list_resource(name, {}, principal=OPERATOR)
            whole = list_resource(name, {}, principal=OPERATOR, fields=["*"])
            with self.subTest(name=name):
                self.assertEqual(
                    [{key: item[key] for key in item if key in spec.listing.fields} for item in whole["items"]],
                    page["items"],
                )
                # A kind whose rows are not its records may list none by its identifier.
                if spec.detail and whole["items"] and spec.identifier in whole["items"][0]:
                    identifier = whole["items"][0][spec.identifier]
                    self.assertEqual(
                        get_resource(name, identifier, principal=OPERATOR, fields=["*"]),
                        get_resource(name, identifier, principal=OPERATOR),
                    )


class _ExampleRecord(TypedDict):
    name: str


def _rows(**_):
    return page_of([])


class ListFieldRegistrationTests(SimpleTestCase):
    def test_fields_repeated_or_dotted_are_refused(self):
        for fields in (("name", "name"), ("parts.name",), ("",)):
            listing = ListRead(_rows, EmptyQuery, _ExampleRecord, fields=fields)
            invalid = ResourceSpec("example.records", "Records", "Example records.", "example.read", listing)
            with (
                self.subTest(fields=fields),
                offering(resources=(invalid,)),
                self.assertRaises(ImproperlyConfigured),
            ):
                held_graph()
