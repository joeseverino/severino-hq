"""The toolchain gate holds the images to taking their build tools from the
lock and mise from its image at min_version."""

from django.test import SimpleTestCase

from tools.pipeline import toolchain_lock as toolchain

DIGEST = "sha256:" + "a" * 64
BASE = f"FROM python:3.15-slim-trixie@{DIGEST} AS tools\n"
MISE = "2026.10.18"


class ImageTests(SimpleTestCase):
    def foreign(self, text):
        return toolchain.foreign_images({"Dockerfile": text}, MISE)

    def test_a_build_tool_from_anywhere_but_the_lock_or_the_pinned_mise_image_fails(self):
        mise = f"ghcr.io/jdx/mise:{MISE}@{DIGEST}"
        for foreign, text in (
            (False, f"{BASE}COPY --from={mise} /usr/local/bin/mise /usr/local/bin/mise\n"),
            *(
                (True, f"{BASE}COPY --from={ref} /usr/local/bin/mise /usr/local/bin/mise\n")
                for ref in (
                    f"ghcr.io/jdx/mise:2026.10.4@{DIGEST}",
                    f"ghcr.io/jdx/mise:{MISE}",
                    f"ghcr.io/jdx/mise@{DIGEST}",
                )
            ),
            (True, f"FROM ghcr.io/astral-sh/uv:0.13.1@{DIGEST} AS uv\n{BASE}COPY --from=uv /uv /usr/local/bin/uv\n"),
            (True, f"{BASE}COPY --from=ghcr.io/astral-sh/uv:0.13.1@{DIGEST} /uv /usr/local/bin/uv\n"),
            (True, f"FROM golang:1.27.2-trixie@{DIGEST} AS controller\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(bool(toolchain.foreign_images({"Dockerfile": text}, MISE)), foreign)
