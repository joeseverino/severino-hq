"""What each kind's record refuses, drops, and keeps of a value it rewrites."""

import copy
import pkgutil
from collections.abc import Iterator
from importlib import import_module
from typing import Any

from django.test import SimpleTestCase
from pydantic import ValidationError

from hq.domains.control_plane.bridge_registry import swept_kinds
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.providers import record_type

from . import record_examples
from .record_examples import ABSENT, AS_GIVEN, Examples, Kept


def _examples() -> Iterator[tuple[str, Examples]]:
    for module in pkgutil.iter_modules(record_examples.__path__):
        yield from import_module(f"{record_examples.__name__}.{module.name}").EXAMPLES.items()


def _steps(field: str) -> list[str | int]:
    return [int(step) if step.isdigit() else step for step in field.split(".")]


def _with(record: dict[str, Any], field: str, value: Any) -> dict[str, Any]:
    changed = copy.deepcopy(record)
    *parents, last = _steps(field)
    node: Any = changed
    for step in parents:
        node = node[step]
    if value is ABSENT:
        del node[last]
    else:
        node[last] = value
    return changed


def _at(record: Any, field: str) -> Any:
    for step in _steps(field):
        record = record[step]
    return record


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

    def test_each_example_is_refused_by_its_field_or_kept_as_it_says(self):
        for kind, examples in _examples():
            spec = OBSERVATIONS[kind]
            for example in examples.changes:
                record = _with(examples.record, example.field, example.value)
                with self.subTest(kind=kind, field=example.field, value=example.value):
                    if isinstance(example, Kept):
                        (kept,), _ = spec.record.clean([record])
                        expected = example.value if example.kept is AS_GIVEN else example.kept
                        self.assertEqual(_at(kept, example.field), expected)
                        continue
                    with self.assertRaises(ValidationError) as refusal:
                        spec.record.model_validate(record)
                    where = {".".join(map(str, found["loc"])) for found in refusal.exception.errors()}
                    self.assertEqual({each for each in where if not f"{each}.".startswith(f"{example.field}.")}, set())
