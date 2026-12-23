"""What a person reads about an action is declared once and read from there.

A command's words live on its declaration (``CapabilitySpec.label``, ``verb``
and ``variants``, ``OutboundWork.label`` and ``verb``, the
``OperationRequest.Action`` choices). Every button, link, remedy and toast
reads them, so the words cannot drift apart: these tests fail on text a call
site or a template writes for itself. A call that names words the declaration
does not have raises where it is drawn.
"""

import ast
import re
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase, tag

from hq.domains.control_plane.models import OperationRequest

from ..capabilities import capability_registry
from ..outbound_work import declared_work
from .facts import ROOT, grouped, scan
from .source import template_files

# Constructors of a control a person presses, and where their label sits.
LABEL_POSITION = {"Ask": 0, "PageAction": 0, "ActionLink": 1, "TopologyAction": 1}
# What a control says (a constructor's label or intent), found by ast-grep: each
# match is read as the one expression it is.
RULES = {
    "says": {
        "any": [
            {"kind": "call", "has": {"field": "function", "regex": rf"(^|\.)({'|'.join(LABEL_POSITION)})$"}},
            {
                "kind": "call",
                "has": {
                    "field": "arguments",
                    "has": {"kind": "keyword_argument", "has": {"field": "name", "regex": "^intent$"}},
                },
            },
        ]
    },
}


def _expression(text: str) -> ast.expr:
    statement = ast.parse(text).body[0]
    assert isinstance(statement, ast.Expr)
    return statement.value


@cache
def _found() -> dict[str, list[tuple[str, ast.expr]]]:
    """Each match in the host's own modules, by rule, as where it is and the expression."""

    def tested(path: Path) -> bool:
        return path.name.startswith("test") or path.name.endswith("_tests.py")

    host = [match for match in scan(RULES, "hq", tests=False) if not tested(match.path)]
    return {
        rule: [(f"{match.path.relative_to(ROOT)}:{match.line}", _expression(match.text)) for match in matches]
        for rule, matches in grouped(host).items()
    }


def _called(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _label(node: ast.Call) -> ast.expr | None:
    position = LABEL_POSITION.get(_called(node))
    if position is None:
        return None
    named = next((keyword.value for keyword in node.keywords if keyword.arg == "label"), None)
    return named if named is not None else (node.args[position] if len(node.args) > position else None)


def _labels(node: ast.AST) -> list[ast.expr]:
    """What a control built at ``node`` says: a constructor's label or intent."""

    if not isinstance(node, ast.Call):
        return []
    said = [keyword.value for keyword in node.keywords if keyword.arg == "intent"]
    return [label, *said] if (label := _label(node)) is not None else said


def _restated(label: ast.expr, words: set[str]) -> list[str]:
    """Declared words a label writes out, on either side of a choice included."""

    return [
        part.value
        for part in ast.walk(label)
        if isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value in words
    ]


def _declared_words() -> set[str]:
    words = {choice.label for choice in OperationRequest.Action}
    words |= {work.words for work in declared_work().values()}
    for spec in capability_registry():
        words |= {spec.words(), *(text for _name, text in spec.variants)}
    return words


def pressed_words(text: str, words: set[str]) -> list[str]:
    """The declared words a sentence tells a person to press, written out.
    Only after "press", "click" or "tap", and only in a declared word's own
    capitals, so ordinary prose that shares a word is never one."""

    named = "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))
    pattern = re.compile(rf"\b(?:[Pp]ress|[Cc]lick|[Tt]ap)\s+[\"“]?({named})(?![\w-])")
    return pattern.findall(text)


@tag("source")
class CallSiteWordsTests(SimpleTestCase):
    """No button, link or toast for a command brings text of its own."""

    def test_no_control_restates_a_declared_word(self):
        words = _declared_words()
        found = [
            f"{where}: {said!r}"
            for where, node in _found().get("says", [])
            for label in _labels(node)
            for said in _restated(label, words)
        ]
        self.assertEqual(found, [], "a declared word is read from its declaration, never written again")

    def test_a_restated_word_is_found_in_each_way_a_control_is_written(self):
        words = {"Remove", "Stop tracking in HQ"}
        with TemporaryDirectory() as directory:
            planted = Path(directory) / "planted.py"
            planted.write_text(
                'PageAction("Remove", url)\n'
                'ActionLink("x", "Stop tracking in HQ" if forget else words, url)\n'
                'row = {"label": "Remove", "value": 1}\n'
                'PageAction(capability_words("infrastructure.resource.remove"), url)\n'
                'Press("example.fix", subject, intent="Remove")\n',
                encoding="utf-8",
            )
            found = sorted(
                (match.line, said)
                for match in scan(RULES, planted)
                if match.rule == "says"
                for label in _labels(_expression(match.text))
                for said in _restated(label, words)
            )
        self.assertEqual(found, [(1, "Remove"), (2, "Stop tracking in HQ"), (5, "Remove")])

    def test_no_template_writes_a_declared_word_as_a_control(self):
        words = _declared_words()
        control = re.compile(r"<(button|a)\b(?![^>]*\btype=\"button\")[^>]*>\s*([^<{]+?)\s*</\1>")
        templates = template_files()
        self.assertTrue(templates)
        found = sorted(
            (name, text)
            for name, path in templates
            for _element, text in control.findall(path.read_text(encoding="utf-8"))
            if text in words
        )
        self.assertEqual(found, [], '{% words "name" %} says it')

    def test_no_template_sentence_tells_a_person_to_press_a_written_word(self):
        """Prose that says which button to press names it with ``{% words %}``,
        so the sentence still matches the button when its words change."""

        found = sorted(
            f"{name}: {named!r}"
            for name, path in template_files()
            for named in pressed_words(path.read_text(encoding="utf-8"), _declared_words())
        )
        self.assertEqual(found, [], '{% words "name" %} says it')


@tag("source")
class DeclaredWordsTests(SimpleTestCase):
    """Every action has the words a surface asks it for."""

    def test_every_command_hq_declares_is_named_for_a_person(self):
        unnamed = [
            spec.name for spec in capability_registry() if spec.handler.__module__.startswith("hq.") and not spec.label
        ]
        self.assertEqual(unnamed, [])
