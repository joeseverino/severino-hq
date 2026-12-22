"""What each kind's record drops of what its schema does not name."""

from collections.abc import Iterator
from typing import Any

from django.test import SimpleTestCase

from hq.domains.control_plane.bridge_registry import swept_kinds
from hq.domains.control_plane.providers import record_type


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


class RecordSchemaTests(SimpleTestCase):
    def test_a_member_the_schema_does_not_name_is_dropped_at_every_depth(self):
        for kind in swept_kinds():
            objects = list(_objects(record_type(kind).__pydantic_core_schema__))
            with self.subTest(kind=kind):
                self.assertTrue(objects)
                kept = [
                    each["cls"]
                    for each in objects
                    if each.get("config", {}).get("extra_fields_behavior", "ignore") != "ignore"
                ]
                self.assertEqual(kept, [])
