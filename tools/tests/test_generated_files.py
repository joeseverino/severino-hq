"""The files .gitattributes marks linguist-generated are the ones the tasks declare they write.

audit:churn and GitHub's diff read the attribute, so a declared file the
attribute misses is counted as hand-written change, and a marked file nothing
declares is hidden from both. lint:drift-gitattributes holds the file's text to
the declarations; this holds what git reads in it.
"""

import json
import subprocess
from unittest import mock

from django.test import SimpleTestCase, tag

from tests.mise_tasks import ROOT, mise_tasks, writes
from tools import gitattributes


def tracked(*pathspec: str) -> set[str]:
    listed = subprocess.run(["git", "ls-files", "-z", "--", *pathspec], cwd=ROOT, capture_output=True, check=True)
    return {name.decode() for name in listed.stdout.split(b"\0") if name}


@tag("source", "tree")
class GeneratedAttributeTests(SimpleTestCase):
    def test_the_attribute_marks_exactly_what_the_tasks_declare(self) -> None:
        declared = {path: tracked(f":(glob){path}") for task in mise_tasks().values() for path in writes(task)}
        for path, files in declared.items():
            with self.subTest(path):
                self.assertTrue(files, f"{path} is declared written, and git tracks no file it names")
        self.assertEqual(tracked(":(attr:linguist-generated)"), set().union(*declared.values()))


class FailedListingTests(SimpleTestCase):
    """A task listing that names no derived file is a failed read, which no writer takes as its source."""

    def test_a_listing_that_declares_no_derived_file_writes_nothing(self) -> None:
        file_task = {"name": "example", "file": "/example/task", "source": "/example/task", "run": []}
        for listing in ([], [file_task]):
            with self.subTest(listing=listing):
                mise_tasks.cache_clear()
                self.addCleanup(mise_tasks.cache_clear)
                answer = subprocess.CompletedProcess([], 0, stdout=json.dumps(listing), stderr="")
                with (
                    mock.patch("tests.mise_tasks.subprocess.run", return_value=answer),
                    self.assertRaises(RuntimeError),
                ):
                    gitattributes.render()
