"""What the structural bar reads as a near-duplicate pair."""

import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from tools.structural import pairs as module

FP = "0" * 512


def unit(path, name, owner="", fp=FP, lines=range(1, 2)):
    return module.Unit(path, name, owner, tuple(fp[i : i + 8] for i in range(0, 512, 8)), lines)


def slots(agreeing):
    """A fingerprint agreeing with FP on this many of its 64 slots."""

    return "0" * 8 * agreeing + "f" * 8 * (64 - agreeing)


def page(rows, total=None, *, more=False, relation="eq", cols=module.COLUMNS):
    answer = {
        "columns": cols,
        "rows": rows,
        "total": len(rows) if total is None else total,
        "total_relation": relation,
        "has_more": more,
    }
    return {"content": [{"text": json.dumps(answer)}]}


class FingerprintTests(SimpleTestCase):
    def test_a_pair_is_near_from_the_threshold_up_and_only_within_one_language(self):
        near = [unit("a.py", "a"), unit("b.py", "b", fp=slots(55)), unit("c.go", "c")]
        far = [unit("a.py", "a"), unit("b.py", "b", fp=slots(54))]
        self.assertEqual([(a.name, b.name) for a, b in module.near_pairs(near)], [("a", "b")])
        self.assertEqual(list(module.near_pairs(far)), [])

    def test_a_function_never_pairs_with_one_defined_inside_it(self):
        outer, inner = unit("a.py", "outer", lines=range(1, 9)), unit("a.py", "inner", lines=range(2, 8))
        apart = unit("a.py", "apart", lines=range(9, 12))
        self.assertEqual(
            [(a.name, b.name) for a, b in module.near_pairs([outer, inner, apart])],
            [("outer", "apart"), ("inner", "apart")],
        )

    def test_banding_finds_a_pair_whose_differing_slots_spoil_the_most_bands(self):
        """Nine differing slots, as far apart as they fit, at every offset: each
        lands in a band of its own wherever the bands are cut, and the pair is
        still found."""

        for offset in range(7):
            differing = {offset + 7 * step for step in range(9)}
            spread = "".join("f" * 8 if i in differing else "0" * 8 for i in range(64))
            with self.subTest(offset=offset):
                self.assertEqual(len(list(module.near_pairs([unit("a.py", "a"), unit("b.py", "b", fp=spread)]))), 1)

    def test_malformed_partial_or_empty_answers_fail_closed(self):
        row = ["a.py", "alpha", "", FP, "1", "2"]
        self.assertEqual(len(module.fingerprints([page([row], 2, more=True), page([row], 2)])), 2)
        for pages in (
            [page([row[:3]])],
            [page([["a.py", "alpha", "", "xyz", "1", "2"]])],
            [page([["a.py", "alpha", "", FP, "3", "2"]])],
            [page([["a.py", "alpha", "", FP, "", "2"]])],
            [page([row], 2)],
            [page([row], 1, more=True)],
            [page([row], relation="gte")],
            [page([row], cols=module.COLUMNS[:3])],
            [page([row], 2, more=True), page([row], 3)],
            [page([["a.py", "alpha", "", "", "1", "2"]])],
            [page([["", "alpha", "", FP, "1", "2"]])],
            [page([["a.py", "alpha", None, FP, "1", "2"]])],
            [{"isError": True, "content": []}],
            [],
        ):
            with self.assertRaises(ValueError):
                module.fingerprints(pages)


class GeneratedTests(SimpleTestCase):
    def test_only_a_file_a_task_declares_it_writes_is_generated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", temp], check=True)
            (root / ".gitattributes").write_text("/api/*.gen.go linguist-generated\n")
            self.assertEqual(module.generated(root, {"api/a.gen.go", "a.gen.go", "api/b.go"}), {"api/a.gen.go"})
