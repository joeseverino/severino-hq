"""compose_plugins stages the candidate's wheels and writes its build arguments."""

import io
import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from django.test import SimpleTestCase

from tools.pipeline import compose_plugins


class ComposeCandidateTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.alpha = self.wheel("example_alpha-2.0-py3-none-any.whl")
        self.beta = self.wheel("example_beta-1.0-py3-none-any.whl")

    def wheel(self, name: str) -> Path:
        path = self.root / name
        path.write_bytes(name.encode())
        return path

    def pinned(self, *names: str) -> Path:
        """A checkout holding a package of each name."""

        checkout = Path(tempfile.mkdtemp(dir=self.root))
        for name in names:
            source = checkout / "packages" / name / "src" / f"example_{name}"
            source.mkdir(parents=True)
            (source.parents[1] / "pyproject.toml").write_text(f'[project]\nname = "example-{name}"\nversion = "2.0"\n')
            (source / "plugin.py").write_text(
                f'plugin = PluginManifest(id="example.{name}", distribution="example-{name}", api_version=57,'
                f' django_apps=("example_{name}",), source_repository="owner/example")\n'
            )
        return checkout

    def compose(self, checkout: Path, *wheels: Path) -> dict[str, str]:
        """What one composition of ``checkout`` stages of ``wheels``; nothing when it is refused."""

        built, out = Path(tempfile.mkdtemp(dir=self.root)), Path(tempfile.mkdtemp(dir=self.root))
        for wheel in wheels:
            (built / wheel.name).write_bytes(wheel.read_bytes())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = compose_plugins.compose(checkout, "owner/example", "c" * 40, built, out)
        staged = {path.name: path.read_text() for path in out.iterdir()}
        self.assertEqual(code, 0 if staged else 1)
        return staged

    def test_each_pinned_package_is_composed_from_its_own_wheel_and_locked_to_the_commit(self):
        checkout = self.pinned("alpha", "beta")
        (checkout / "retired.json").write_text('["example.gamma"]')
        staged = self.compose(checkout, self.alpha, self.beta)
        locked = json.loads(staged["plugin-lock.json"])["plugins"]
        self.assertEqual([entry["plugin"] for entry in locked], ["example.alpha", "example.beta"])
        self.assertEqual({entry["source_commit"] for entry in locked}, {"c" * 40})
        named = json.loads(staged["extension-lock.json"])["extensions"]
        self.assertEqual([{"plugin": entry.pop("extension"), **entry} for entry in named], locked)
        self.assertEqual(locked[0]["artifact_sha256"], compose_plugins.sha256(self.alpha))
        self.assertEqual(staged["references"], "example_alpha.plugin:plugin,example_beta.plugin:plugin\n")
        self.assertEqual(json.loads(staged["plugin-retired.json"]), ["example.gamma"])

        for why, wheels in (
            ("a package with no wheel", (self.alpha,)),
            ("a wheel of no package", (self.alpha, self.beta)),
        ):
            with self.subTest(why):
                held = checkout if len(wheels) == 1 else self.pinned("alpha")
                self.assertEqual(self.compose(held, *wheels), {})

    def test_a_composition_of_no_extensions_is_the_host_alone(self):
        staged = self.compose(self.pinned())
        self.assertEqual(
            json.loads(staged.pop("plugin-lock.json")), {"schema_version": 1, "host": "severino-hq", "plugins": []}
        )
        self.assertEqual((staged["references"], staged["plugin-retired.json"]), ("\n", "[]\n"))

    def test_a_candidate_is_staged_with_no_lock_so_it_is_never_admitted(self):
        out = self.root / "candidate"
        with redirect_stdout(io.StringIO()):
            compose_plugins.main(
                ["--candidate", "--wheel", str(self.beta), "--wheel", str(self.alpha), "--out", str(out)]
            )
        staged = {path.name: path.read_text() for path in out.iterdir()}
        self.assertEqual(staged.keys() - {"digests"}, {self.alpha.name, self.beta.name, "references"})
        self.assertEqual(staged["references"], "example_alpha.plugin:plugin,example_beta.plugin:plugin\n")
        self.assertIn(f"{compose_plugins.sha256(self.alpha)}  {self.alpha.name}", staged["digests"])

        for argv in (
            # A wheel no commit names is staged only as a candidate.
            ("--wheel", str(self.alpha)),
            (
                "--candidate",
                "--wheel",
                str(self.alpha),
                "--wheel",
                str(self.wheel("example_alpha-1.0-py3-none-any.whl")),
            ),
            ("--candidate", "--wheel", str(self.alpha), "--wheels", str(self.root)),
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                try:
                    code = compose_plugins.main([*argv, "--out", str(self.root / "out")])
                except SystemExit as stopped:
                    code = stopped.code
                self.assertTrue(code)
