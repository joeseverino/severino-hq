"""A sentence a page shows closes through ``ended``, never on a bare period after a value.

One rule for the host and its extensions, kept in ``hq.platform.core.plugin_validation``, which
says what it refuses and what it leaves bare. ``lint:sentence-ends`` holds the
host's code that builds page text to it.
"""

import ast
import io
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from hq.platform.core import plugin_validation as validation
from hq.platform.core.plugin_validation import _closes_by_hand, sentence_closes


class SentenceEndRuleTests(SimpleTestCase):
    def test_a_sentence_closing_on_a_value_is_refused_and_every_other_end_left_bare(self):
        for source, found in (
            ('detail = f"Renews itself through {registrar}."', ["registrar"]),
            ("detail = f\"Renews at {registrar or 'its registrar'}.\"", ["registrar or 'its registrar'"]),
            ('body = f"Issued by {issuer}. It renews itself."', ["issuer"]),
            ("""body = f"Running as {where}.{f' Fixed in {fixed}' if fixed else ''}\"""", ["where"]),
            ('body = f"Runs {running}" + (f". {stage}." if stage else ".")', ["running", "stage"]),
            ('body = "Through " + registrar + "."', ["registrar"]),
            ('created_message = "Expense saved: {target}."', ["Expense saved: {target}."]),
            ('detail = ended(f"Renews itself through {registrar}")', []),
            # A dot inside a name ends no sentence.
            ('a = f"{host}.{zone}"\nb = f"{name}.json"\nc = name.removeprefix(f"{noun}.")', []),
            ('d = destination.name + ".part"\ne = stem + f".{suffix}"', []),
            # HQ's own words close bare.
            ('a = f"From readings {when(read_at)}."\nb = f"Plugin {name!r}."\nc = f"{share:.0%}."', []),
            ('d = f"Then press {CHECK_AGAIN}."\ne = f"Then press {CONTROLLER_REFRESH.words()}."', []),
            ("f = f\"It is {'due' if due else 'not due'}.\"", []),
            # An exception and markup are no page's sentence.
            ('raise ValueError(f"Unknown kind {kind}.")\nhtml = format_html("From {}.", link)', []),
        ):
            with self.subTest(source):
                self.assertEqual([value for _line, value in _closes_by_hand(ast.parse(source))], found)


class ExtensionSentenceTests(SimpleTestCase):
    """An extension's tree is read by the same rule, where ``ended`` reaches it."""

    def test_a_sentence_closed_by_hand_is_found_where_page_text_is_built(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, source in {
                "example/views.py": 'detail = f"Logged by {device}."\nkept = ended(f"Logged by {device}")\n',
                "example/tests/test_views.py": 'expected = f"Logged by {device}."\n',
                "example/management/commands/load.py": 'said = f"Loaded {path}."\n',
            }.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(source, encoding="utf-8")

            self.assertEqual(sentence_closes(root), ["example/views.py:1: device"])
            # Handed modules, as the host's gate hands those a change touched, it reads those alone.
            self.assertEqual(
                sentence_closes(root, root / "example/tests", root / "example/management/commands/load.py"), []
            )
            said = io.StringIO()
            with redirect_stdout(said), patch("sys.argv", ["hq.platform.core.plugin_validation", str(root)]):
                self.assertEqual(validation.main(), 1)
            self.assertIn("example/views.py:1: device", said.getvalue())
