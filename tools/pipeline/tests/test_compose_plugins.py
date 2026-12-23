"""compose_plugins stages the candidate's wheels and writes its build arguments."""

import io
import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from tools.pipeline import compose_plugins

A, B = "a" * 64, "b" * 64


class ComposeCandidateTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.alpha = self.wheel("example_alpha-2.0-py3-none-any.whl")
        self.beta = self.wheel("example_beta-1.0-py3-none-any.whl")

    def wheel(self, name: str) -> Path:
        path = self.root / name
        path.write_bytes(name.encode())
        return path

    def admitted(self, wheel: Path, policy: str = A, digest: str | None = None) -> dict:
        return {
            "distribution": compose_plugins.distribution_of(wheel),
            "artifact_sha256": digest or compose_plugins.sha256(wheel),
            "policy_sha256": policy,
        }

    def compose(self, *argv: str, wheels: tuple[Path, ...] = (), merged: list[dict] | None = None) -> dict[str, str]:
        """What one composition of ``wheels`` stages in a directory that held an
        earlier one's lock, Cordon merging their entries into ``merged``, or
        refusing them when it is None; nothing when it is refused."""

        tool = self.root / "cordon-lock"
        answer = "exit 1" if merged is None else f"cat <<'EOF'\n{json.dumps({'plugins': merged})}\nEOF"
        tool.write_text(f"#!/bin/sh\n{answer}\n")
        tool.chmod(0o755)
        out = Path(tempfile.mkdtemp(dir=self.root))
        given = [part for wheel in wheels for part in ("--wheel", str(wheel))]
        if "--candidate" in argv:
            (out / "plugin-lock.json").write_text("{}")
        elif wheels:
            given += [part for wheel in wheels for part in ("--entry", str(wheel))]
        with (
            patch.object(compose_plugins, "CORDON_LOCK", str(tool)),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            code = compose_plugins.main([*argv, *given, "--out", str(out)])
        staged = {path.name: path.read_text() for path in out.iterdir()}
        self.assertEqual(code, 0 if staged else 1)
        return staged

    def test_only_the_wheels_one_policy_admitted_are_composed(self):
        alpha = self.admitted(self.alpha)
        staged = self.compose("--policy-sha256", A, wheels=(self.alpha,), merged=[alpha])
        self.assertEqual(json.loads(staged["plugin-lock.json"]), {"plugins": [alpha]})
        self.assertEqual(staged["references"], "example_alpha.plugin:plugin\n")
        self.assertEqual(staged["policy-sha256"], f"{A}\n")
        self.assertIn(self.alpha.name, staged)

        both = (self.alpha, self.beta)
        for why, wheels, merged, argv in (
            ("a wheel with no entry", (self.alpha,), [self.admitted(self.beta)], ()),
            ("not the admitted artifact", (self.alpha,), [self.admitted(self.alpha, digest="0" * 64)], ()),
            ("two policies", both, [alpha, self.admitted(self.beta, policy=B)], ()),
            ("a policy that is not this one's", (self.alpha,), [alpha], ("--policy-sha256", B)),
            ("a merge Cordon refused", (self.alpha,), None, ()),
        ):
            with self.subTest(why):
                self.assertEqual(self.compose(*argv, wheels=wheels, merged=merged), {})

    def test_a_composition_of_no_extensions_is_the_host_alone_under_the_policy_it_states(self):
        staged = self.compose("--policy-sha256", A)
        self.assertEqual(
            json.loads(staged.pop("plugin-lock.json")), {"schema_version": 1, "host": "severino-hq", "plugins": []}
        )
        self.assertEqual((staged["references"], staged["policy-sha256"]), ("\n", f"{A}\n"))
        self.assertFalse([name for name in staged if name.endswith(".whl")])
        for argv in ((), ("--policy-sha256", "not-a-digest")):
            with self.subTest(argv=argv):
                self.assertEqual(self.compose(*argv), {})

    def test_a_candidate_is_staged_with_no_lock_so_it_is_never_admitted(self):
        staged = self.compose("--candidate", wheels=(self.beta, self.alpha))
        self.assertEqual(staged.keys() - {"digests"}, {self.alpha.name, self.beta.name, "references"})
        self.assertEqual(staged["references"], "example_alpha.plugin:plugin,example_beta.plugin:plugin\n")
        self.assertIn(f"{compose_plugins.sha256(self.alpha)}  {self.alpha.name}", staged["digests"])

        for argv in (
            # A wheel with no entry is no candidate unless it is asked for as one.
            ("--wheel", str(self.alpha), "--policy-sha256", A),
            (
                "--candidate",
                "--wheel",
                str(self.alpha),
                "--wheel",
                str(self.wheel("example_alpha-1.0-py3-none-any.whl")),
            ),
            ("--candidate", "--wheel", str(self.alpha), "--entry", str(self.alpha)),
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                try:
                    code = compose_plugins.main([*argv, "--out", str(self.root / "out")])
                except SystemExit as stopped:
                    code = stopped.code
                self.assertTrue(code)
