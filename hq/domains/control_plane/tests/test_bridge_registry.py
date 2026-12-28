"""What the registry refuses to emit for the controller."""

from dataclasses import replace
from unittest.mock import patch

from django.test import SimpleTestCase

from hq.domains.control_plane import bridge_registry
from hq.domains.control_plane.provider_adapters import caddy


class DeclarationTests(SimpleTestCase):
    def test_two_declarations_that_differ_under_one_name_are_refused(self):
        other = replace(caddy.SHARED[0], schema=dict[str, str], description="Another.")
        with (
            patch.object(caddy, "SHARED", (*caddy.SHARED, other)),
            self.assertRaisesMessage(ValueError, "Two declarations"),
        ):
            bridge_registry.schemas()

    def test_two_values_under_one_constant_are_refused(self):
        with self.assertRaisesMessage(ValueError, "its own controller constant"):
            bridge_registry._enumeration("Example", ("example.a_b", "example_a.b"), "Example")
