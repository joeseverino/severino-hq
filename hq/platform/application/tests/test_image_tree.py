"""image:verify:tree holds the composed suite's tree to the image's /app, whatever form a dockerignore line or the COPY takes."""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, tag

ROOT = Path(__file__).resolve().parents[4]
CHECK = "mise-tasks/image/verify/tree"
# A `. ./tools/lib/<name>` line, the way a task or a library sources another.
SOURCED = re.compile(r"^[ \t]*\. \./tools/lib/(\S+)", re.MULTILINE)

# A checkout's files, and what the image built from it holds in /app with
# this repository's Dockerfile and Dockerfile.dockerignore: docs/ is not
# admitted, controller/ and mise.toml are other stages' inputs, and the
# controller's host programs, the host's events Worker's bundle and the
# bytecode beside a module are built.
CHECKOUT = ("hq/app.py", "hq/README.md", "deploy/unit.sh", "docs/guide.md", "controller/main.go", "mise.toml")
SHIPPED = (
    "hq/app.py",
    "hq/README.md",
    "deploy/unit.sh",
    "deploy/bin/hq-host",
    "deploy/bin/hq-secrets",
    "deploy/bin/hq-edge",
    "deploy/workerd/index.js",
    "hq/__pycache__/app.cpython-315.pyc",
)

# The image's /app, printed by a docker that answers every call with it.
FAKE_DOCKER = '#!/bin/sh\ncat "${FAKE_APP_LISTING:?}"\n'


def copy_libraries(root: Path, checkout: Path, path: str) -> None:
    """Copy into ``checkout`` the libraries ``path`` sources, and theirs, read from its own lines."""

    for library in SOURCED.findall((root / path).read_text()):
        if not (checkout / "tools/lib" / library).exists():
            (checkout / "tools/lib").mkdir(parents=True, exist_ok=True)
            shutil.copy(root / "tools/lib" / library, checkout / "tools/lib")
            copy_libraries(root, checkout, f"tools/lib/{library}")


@tag("source")
class ImageTreeTests(SimpleTestCase):
    def check(self, listing: tuple[str, ...], dockerfile: str | None = None) -> subprocess.CompletedProcess[str]:
        """The check, run in a copy of this checkout's build inputs, against an image whose /app lists ``listing``."""

        with tempfile.TemporaryDirectory() as folder:
            checkout = Path(folder) / "checkout"
            for name in CHECKOUT:
                (checkout / name).parent.mkdir(parents=True, exist_ok=True)
                (checkout / name).write_text(name)
            (checkout / "Dockerfile").write_text(dockerfile or (ROOT / "Dockerfile").read_text())
            shutil.copy(ROOT / "Dockerfile.dockerignore", checkout)
            copy_libraries(ROOT, checkout, CHECK)
            subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
            bin_dir = Path(folder) / "bin"
            bin_dir.mkdir()
            (bin_dir / "docker").write_text(FAKE_DOCKER)
            (bin_dir / "docker").chmod(0o755)
            (Path(folder) / "listing").write_text("".join(f"{path}\n" for path in listing))
            environment = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_APP_LISTING": str(Path(folder) / "listing"),
                "TMPDIR": folder,
            }
            return subprocess.run(
                ["/bin/sh", str(ROOT / CHECK)],
                check=False,
                cwd=checkout,
                env=environment,
                capture_output=True,
                text=True,
            )

    def test_a_path_only_one_of_the_suite_and_the_image_holds_is_named(self) -> None:
        def without(gone: str) -> tuple[str, ...]:
            return tuple(path for path in SHIPPED if path != gone)

        dockerfile = (ROOT / "Dockerfile").read_text()
        copy = next(line for line in dockerfile.splitlines() if line.startswith("COPY --exclude="))
        # Flags over several lines, which the suite's reading of the Dockerfile cannot take.
        split = dockerfile.replace(copy, copy.replace(" --exclude=", " \\\n    --exclude="))
        bytecode = "hq/__pycache__/gone.cpython-315.pyc"
        for why, listing, written, named in (
            ("the suite's tree", SHIPPED, None, ()),
            ("a re-admission the suite's reading drops", (*SHIPPED, "docs/guide.md"), None, ("docs/guide.md",)),
            ("an exclusion after an admission", without("hq/README.md"), None, ("hq/README.md",)),
            ("COPY flags the suite cannot read", SHIPPED, split, ("controller/main.go", "mise.toml")),
            ("bytecode beside no module", (*SHIPPED, bytecode), None, (bytecode,)),
            ("a built program missing", without("deploy/bin/hq-host"), None, ("deploy/bin/hq-host",)),
        ):
            with self.subTest(why):
                result = self.check(listing, written)
                self.assertEqual(result.returncode, 1 if named else 0, result.stderr)
                for path in named:
                    self.assertIn(path, result.stderr)
