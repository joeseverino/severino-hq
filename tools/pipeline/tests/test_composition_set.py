"""Compose builds only from a composition set it can read, and masks every name an extension goes by."""

import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.pipeline import composition_set

ALPHA = {"id": "example.alpha_one", "repository": "example/alpha-extensions", "path": "packages/alpha-one"}
GAMMA = {"id": "example.gamma", "repository": "example/gamma"}


class CompositionSetTests(SimpleTestCase):
    def write(self, secret: str) -> tuple[int, str | None]:
        """The exit, and the set as written, or None when none was."""

        target = Path(self.enterContext(tempfile.TemporaryDirectory()), "composition-set.json")
        with mock.patch.dict("os.environ", {"COMPOSITION_EXTENSIONS": secret}), redirect_stdout(StringIO()):
            status = composition_set.main(["write", str(target)])
        return status, target.read_text() if target.exists() else None

    def test_only_a_set_compose_can_build_is_written(self):
        for composition in ({"extensions": [ALPHA, GAMMA], "retired": ["example.beta"]}, {"extensions": []}):
            with self.subTest(composition=composition):
                secret = json.dumps(composition)
                self.assertEqual(self.write(secret), (0, secret))
        for secret in (
            "",
            "not json",
            json.dumps({"extension": []}),
            json.dumps({"extensions": [GAMMA], "retired": ["example.gamma"]}),
            json.dumps({"extensions": [], "retired": [""]}),
            json.dumps({"extensions": [], "retired": "example.gamma"}),
            # A path outside its repository, or one a shell would split.
            *(json.dumps({"extensions": [{**GAMMA, "path": path}]}) for path in ("../other", "/abs", "a b", "")),
        ):
            with self.subTest(secret=secret):
                self.assertEqual(self.write(secret), (1, None))

    def test_every_spelling_of_every_name_is_masked_in_every_case(self):
        masked = set(composition_set.masks({"extensions": [ALPHA], "retired": ["example.beta_two"]}))
        for name in (
            "example.alpha_one",
            "example/alpha-extensions",
            "alpha-extensions",
            "alpha_extensions",
            "alpha_one",
            "alpha-one",
            "example.beta_two",
            "beta-two",
        ):
            with self.subTest(name=name):
                self.assertLessEqual({name, name[0].upper() + name[1:], name.upper()}, masked)
        # One at its repository's root has no path to mask, never the dot that stands for it.
        self.assertNotIn(".", composition_set.masks({"extensions": [GAMMA]}))
