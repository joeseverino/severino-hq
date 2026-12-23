"""Compose verifies every admission against the signer its set declares before anything is composed."""

import hashlib
import json
import subprocess
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from django.test import SimpleTestCase

from tools.pipeline import verify_admissions

POLICY = b'{"version": 1}\n'
POLICY_SHA = hashlib.sha256(POLICY).hexdigest()
WORKFLOW = ".github/workflows/admit-plugin.yml"
WHEEL = "example_alpha-1.0-py3-none-any.whl"


def flag(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


class VerifyAdmissionsTests(SimpleTestCase):
    def verify(self, *extensions: dict, node_fails: bool = False) -> tuple[list[list[str]], list[str] | None, str]:
        """Each verification asked of node, compose_plugins' arguments (None
        when the composition is refused) and what was printed."""

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "policy.json").write_bytes(POLICY)
        listed = []
        for extension in extensions:
            asked = {"policy": POLICY, "wheel": WHEEL, "files": ("statement", "bundle", "wheel")} | extension
            listed.append({"id": asked["id"], "repository": asked["repository"], "workflow": WORKFLOW})
            directory = root / "artifacts" / asked["id"] / "nested"
            directory.mkdir(parents=True)
            held = {
                "statement": (
                    "admission.json",
                    json.dumps({"policy": {"sha256": hashlib.sha256(asked["policy"]).hexdigest()}}),
                ),
                "bundle": ("admission.sigstore.json", "{}"),
                "wheel": (asked["wheel"], "wheel"),
            }
            for name, text in (held[file] for file in asked["files"]):
                (directory / name).write_text(text)
        (root / "set.json").write_text(json.dumps({"extensions": listed}))
        calls: list[list[str]] = []

        def run(args, check, stdout):
            calls.append(list(args))
            if node_fails and check:
                raise subprocess.CalledProcessError(1, args)
            stdout.write(b'{"verified": true}\n')

        paths = {
            "policy": "policy.json",
            "set": "set.json",
            "artifacts": "artifacts",
            "cordon": "cordon",
            "out": "args",
        }
        printed = StringIO()
        with redirect_stdout(printed):
            status = verify_admissions.main(
                [part for name, path in paths.items() for part in (f"--{name}", str(root / path))], run=run
            )
        out = root / "args"
        self.assertEqual(status == 0, out.exists())
        return calls, out.read_text().split() if out.exists() else None, printed.getvalue()

    def test_each_admission_is_verified_against_the_signer_the_set_declares(self):
        calls, args, _ = self.verify(
            {"id": "example.alpha", "repository": "example/alpha"},
            {"id": "example.beta", "repository": "example/extensions"},
        )
        self.assertEqual(
            [(flag(call, "--identity"), flag(call, "--plugin-id"), flag(call, "--policy-sha")) for call in calls],
            [
                (f"https://github.com/{repository}/{WORKFLOW}@refs/heads/main", plugin, POLICY_SHA)
                for repository, plugin in (("example/alpha", "example.alpha"), ("example/extensions", "example.beta"))
            ],
        )
        self.assertEqual(args[:2], ["--policy-sha256", POLICY_SHA])
        self.assertEqual(
            [Path(each).name for each in args[2:]], ["--entry", "verified-entry.json", "--wheel", WHEEL] * 2
        )

        # A composition of no extensions still states its policy.
        self.assertEqual(self.verify()[:2], ([], ["--policy-sha256", POLICY_SHA]))

    def test_an_admission_that_cannot_be_composed_is_refused_before_it_is_verified(self):
        alpha = {"id": "example.alpha", "repository": "example/alpha"}
        for reason, shape in (
            ("missing its admission statement, bundle or wheel", {"files": ("bundle", "wheel")}),
            ("missing its admission statement, bundle or wheel", {"files": ("statement", "wheel")}),
            ("missing its admission statement, bundle or wheel", {"files": ("statement", "bundle")}),
            ("whose name is not a wheel's", {"wheel": "example_alpha.whl"}),
            ("whose name is not a plain file name", {"wheel": "example$alpha-1.0-py3-none-any.whl"}),
            ("was admitted under policy", {"policy": b"another policy"}),
            ("has no repository, workflow or id", {"repository": ""}),
        ):
            with self.subTest(reason=reason, **shape):
                calls, args, printed = self.verify(alpha | shape)
                self.assertEqual((calls, args), ([], None))
                self.assertIn(reason, printed)
        # A signature that does not verify stops the composition.
        self.assertIsNone(self.verify(alpha, node_fails=True)[1])
