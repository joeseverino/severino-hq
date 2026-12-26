"""A sentence a page shows closes through ``ended``, never on a bare period after a value.

One rule for the host and its extensions, kept in ``hq.platform.core.plugin_validation``, which
says what it refuses and what it leaves bare. ``lint:sentence-ends`` holds the
host's code that builds page text to it.
"""

import ast

from django.test import SimpleTestCase

from hq.platform.core.plugin_validation import _closes_by_hand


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
