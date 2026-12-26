"""What a checkout may put in the image."""

import unittest
from pathlib import Path

from django.test import tag

ROOT = Path(__file__).resolve().parents[4]


# The image is built without its .dockerignore, so this runs from a checkout.
@tag("source")
class ImageContextTests(unittest.TestCase):
    def test_the_image_is_built_from_named_paths_only(self):
        lines = [
            line for line in (ROOT / "Dockerfile.dockerignore").read_text().splitlines() if line and line[0] != "#"
        ]
        admitted = [line.removeprefix("!").rstrip("/") for line in lines if line.startswith("!")]

        # Everything is excluded first, so an untracked file cannot slip in.
        self.assertEqual(lines[0], "*")
        self.assertEqual([path for path in admitted if not (ROOT / path).exists()], [])
