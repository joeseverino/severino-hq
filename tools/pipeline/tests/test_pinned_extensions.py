"""The pinned commit is what a job builds, and nothing it prints names an extension it has not masked."""

import json
import os
import re
import subprocess
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.pipeline import pinned_extensions

REPOSITORY = "owner/example-extensions"


class PinnedExtensionsTests(SimpleTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source, self.job = self.work / "source", self.work / "job"
        self.output = self.work / "output"
        (self.job / "composition").mkdir(parents=True)
        (self.work / "gh").write_text("#!/bin/sh\n")
        (self.work / "gh").chmod(0o755)
        self.source.mkdir()
        self.git("init", "-q", "-b", "main")
        self.package("alpha")
        self.package("beta")
        (self.source / "retired.json").write_text('["example.gamma-ray"]\n')
        self.first = self.commit()
        self.package("delta")
        self.commit()

    def git(self, *arguments: str) -> str:
        said = ["-c", "user.name=example", "-c", "user.email=ci@example.com", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", "-C", self.source, *said, *arguments], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self) -> str:
        self.git("add", ".")
        self.git("commit", "--no-verify", "-qm", "example")
        return self.git("rev-parse", "HEAD")

    def package(self, name: str, repository: str = REPOSITORY) -> None:
        source = self.source / "packages" / name / "src" / f"example_{name}"
        source.mkdir(parents=True, exist_ok=True)
        (source.parents[1] / "pyproject.toml").write_text(f'[project]\nname = "example-{name}"\nversion = "1.0"\n')
        (source / "plugin.py").write_text(
            f'plugin = PluginManifest(id="example.{name}", distribution="example-{name}",'
            f' django_apps=("example_{name}",), source_repository="{repository}")\n'
        )

    def fetch(self, commit: str, command: str = "fetch") -> tuple[int, str]:
        """A job's ``command`` where the tree pins ``commit``, git sent to ``source`` for GitHub, and what it printed."""

        (self.job / "composition" / "extensions.json").write_text(json.dumps({"commit": commit}))
        sent = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.source.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"git@github.com:{REPOSITORY}.git",
        }
        given = {"EXTENSIONS_REPOSITORY": REPOSITORY, "EXTENSIONS_DEPLOY_KEY": "key", "WITHHELD_DIR": str(self.work)}
        given["GITHUB_OUTPUT"] = str(self.output)
        given["PATH"] = f"{self.work}{os.pathsep}{os.environ['PATH']}"
        previous = Path.cwd()
        os.chdir(self.job)
        self.addCleanup(os.chdir, previous)
        with mock.patch.dict(os.environ, sent | given), redirect_stdout(StringIO()) as printed:
            code = pinned_extensions.main([command])
        return code, printed.getvalue()

    def unmasked(self, printed: str) -> list[str]:
        """The lines GitHub shows that name an extension or the repository, each mask read as it comes."""

        hidden, shown = set(), []
        for line in printed.splitlines():
            if line.startswith("::add-mask::"):
                hidden.add(line.removeprefix("::add-mask::"))
            else:
                for name in sorted(hidden, key=len, reverse=True):
                    line = line.replace(name, "***")
                shown.append(line)
        return [line for line in shown if re.search("example|alpha|beta|delta|gamma", line)]

    def test_the_pinned_commit_is_what_is_built_whatever_came_after_it(self):
        code, printed = self.fetch(self.first)
        self.assertEqual((code, self.unmasked(printed)), (0, []))
        self.assertEqual([each.name for each in pinned_extensions.packages()], ["alpha", "beta"])
        self.assertEqual(pinned_extensions.retired(), ["example.gamma-ray"])
        masks = set(printed.splitlines())
        for name in (REPOSITORY, "example-extensions", "example.alpha", "alpha", "ALPHA", "Example_beta", "Gamma_ray"):
            with self.subTest(name):
                self.assertIn(f"::add-mask::{name}", masks)

    def test_a_commit_the_repository_does_not_hold_or_a_package_of_another_is_refused_by_no_name(self):
        for commit in ("0" * 40, None):
            with self.subTest(commit):
                if commit is None:
                    self.package("beta", repository="owner/example-other")
                    commit = self.commit()
                code, printed = self.fetch(commit)
                self.assertEqual((code, self.unmasked(printed)), (1, []))
            subprocess.run(["rm", "-rf", self.job / "extensions"], check=True)

    def test_a_tree_pins_a_full_commit_or_none(self):
        self.assertEqual(self.fetch(""), (0, "This tree pins no extensions.\n"))
        self.assertEqual(pinned_extensions.packages(), [])
        for short in (self.first[:12], "main"):
            with self.subTest(short), self.assertRaisesRegex(SystemExit, "full 40-character commit"):
                self.fetch(short)

    def told(self, commit: str, code: int = 0) -> str:
        """What a run of Renovate is told where the tree pins ``commit``, by a step that names nothing."""

        self.output.write_text("")
        answered, printed = self.fetch(commit, "newer")
        self.assertEqual((answered, self.unmasked(printed)), (code, []))
        return self.output.read_text()

    def test_the_pin_may_move_to_main_and_only_where_main_holds_it_and_other_files(self):
        main = self.git("rev-parse", "HEAD")
        self.assertEqual(self.told(self.first), f"pinned={self.first}\nnewer={main}\n")
        self.git("checkout", "-qb", "example")
        self.package("epsilon")
        unmerged = self.commit()
        for stays in (main, unmerged, ""):
            with self.subTest(stays):
                self.assertEqual(self.told(stays), "")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "--no-verify", "-qm", "example", "example")
        self.assertEqual(self.told(unmerged), "", "the merge that brings the pinned commit moves nothing")
        merge = self.git("rev-parse", "HEAD")
        self.assertEqual(self.told(self.first), f"pinned={self.first}\nnewer={merge}\n")

    def test_a_main_that_cannot_be_read_is_refused_by_no_name(self):
        self.git("branch", "-m", "main", "example")
        self.assertEqual(self.told(self.first, code=1), "")
