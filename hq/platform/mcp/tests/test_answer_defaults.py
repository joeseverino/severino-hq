"""A success leaves out each field that holds its default, and its tool's
schema says that default; what its type leaves untyped, and a refusal, are
answered whole. MCP and the operator's shell (``hq_call``) answer each alike."""

import io
import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Annotated, Any, TypedDict
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase
from pydantic import create_model

from hq.platform.application.json_schemas import Written

from ..binding import Tool
from ..server import ToolServer, _answer
from ..shapes import answer_schema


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


class ExampleKey(StrEnum):
    FIRST = "first"
    LAST = "last"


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
    def answered(self, result: Any) -> Any:
        """``result``, returned by a tool answering ``ExampleAnswer``, as MCP
        and the operator's shell each answer it, held to be the same."""

        tool = Tool("example_tool", "", {}, {}, create_model("NoArguments"), lambda: result, answers=ExampleAnswer)
        answer = _answer(result, tool)
        shell = io.StringIO()
        refused = result.get("ok") is False
        with (
            mock.patch("hq.platform.core.management.commands.hq_call.mcp", ToolServer({tool.name: tool})),
            mock.patch("sys.stdin", io.StringIO(json.dumps({"tool": tool.name}))),
            self.assertRaises(CommandError) if refused else mock.MagicMock(),
        ):
            call_command("hq_call", stdout=shell)

        self.assertIs(answer.is_error, refused)
        self.assertEqual(json.loads(answer.content[0].text), answer.structured_content)
        self.assertEqual(json.loads(shell.getvalue()), answer.structured_content)
        return answer.structured_content

    def test_a_success_says_each_field_past_its_default_and_a_refusal_says_all(self):
        refusal = {"ok": False, "error": {"code": "forbidden", "message": "Not yours."}}
        held = {"ok": True, "status": "awaiting_approval", "approval": {"id": "example-approval"}}
        for result, said in (
            ({"items": [ITEM]}, {"items": [SAID]}),
            # A field that takes null keeps its empty text.
            ({"items": [{**ITEM, "parent": ""}]}, {"items": [SAID | {"parent": ""}]}),
            (held | {"items": [ITEM]}, held | {"items": [SAID]}),
            (refusal, refusal),
        ):
            with self.subTest(result):
                self.assertEqual(self.answered(result), said)

    def test_the_listed_schema_states_each_default_and_requires_none_of_them(self):
        item = answer_schema(ExampleAnswer)["properties"]["items"]["items"]

        # Text is left out when empty, as every field that can be empty is; a figure is always said.
        self.assertEqual(item["required"], ["count"])
        fields = item["properties"]
        said = {name: fields[name]["default"] for name in ("note", "hidden", "tags", "parent", "link", "by_name")}
        self.assertEqual(said, {"note": "", "hidden": False, "tags": [], "parent": None, "link": {}, "by_name": {}})
        self.assertNotIn("default", fields["count"])

    def test_the_names_of_a_map_are_self_contained_too(self):
        self.assertEqual(answer_schema(dict[ExampleKey, str])["propertyNames"]["enum"], ["first", "last"])
