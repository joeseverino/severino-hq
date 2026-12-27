"""A success leaves out each field that holds its default, and what its type
leaves untyped is answered whole."""

import json
from dataclasses import asdict, dataclass
from typing import Annotated, Any, TypedDict

from django.test import SimpleTestCase
from pydantic import create_model

from hq.platform.application.json_schemas import Written

from ..binding import Tool
from ..server import _answer


@dataclass(frozen=True)
class ExampleLink:
    url: str
    method: str = "GET"
    reason: str = ""


class ExampleItem(TypedDict):
    label: str
    note: str
    hidden: bool
    tags: list[str]
    parent: str | None
    # A figure, whose zero is said.
    count: int
    link: Annotated[dict[str, Any], Written(ExampleLink)]
    # Untyped: a JSON Schema, a record.
    schema: dict[str, Any]
    by_name: dict[str, str]


class ExampleAnswer(TypedDict):
    items: list[ExampleItem]


ITEM = {
    "label": "Example",
    "note": "",
    "hidden": False,
    "tags": [],
    "parent": None,
    "count": 0,
    "link": asdict(ExampleLink("/example/")),
    "schema": {"type": "object", "additionalProperties": False, "required": [], "default": ""},
    "by_name": {"empty": ""},
}
# A part written from a dataclass is read by its type's own defaults, and what
# the type leaves untyped is answered as it is.
SAID = {name: ITEM[name] for name in ("label", "count", "schema", "by_name")} | {"link": {"url": "/example/"}}


class AnswerDefaultTests(SimpleTestCase):
    def test_a_success_says_each_field_past_its_default(self):
        held = {"ok": True, "status": "awaiting_approval", "approval": {"id": "example-approval"}}
        tool = Tool("example_tool", "", {}, {}, create_model("NoArguments"), dict, answers=ExampleAnswer)
        for result, said in (
            ({"items": [ITEM]}, {"items": [SAID]}),
            # A field that takes null keeps its empty text.
            ({"items": [{**ITEM, "parent": ""}]}, {"items": [SAID | {"parent": ""}]}),
            (held | {"items": [ITEM]}, held | {"items": [SAID]}),
        ):
            with self.subTest(result):
                answer = _answer(result, tool)

                self.assertEqual(json.loads(answer.content[0].text), said)
                self.assertEqual(answer.structured_content, said)
