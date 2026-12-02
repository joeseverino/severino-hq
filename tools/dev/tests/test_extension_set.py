"""setup:extensions names the set Compose would build from the same checkouts."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.dev.extension_set import extension_set
from tools.task import trusted_mise

MANIFEST = (
    'plugin = PluginManifest(id="example.{name}", distribution="example-{name}", django_apps=("example_{name}",))\n'
)


class ExtensionSetTests(SimpleTestCase):
    def checkout(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def package(self, root: Path, name: str) -> Path:
        (root / "src" / f"example_{name}").mkdir(parents=True)
        (root / "pyproject.toml").write_text(f'[project]\nname = "example-{name}"\n')
        (root / "src" / f"example_{name}" / "plugin.py").write_text(MANIFEST.format(name=name))
        return root

    def test_every_package_of_a_repository_of_them_is_named(self):
        repository = self.checkout()
        (repository / "pyproject.toml").write_text("[tool.uv.workspace]\n")
        beta = self.package(repository / "packages" / "beta", "beta")
        alpha = self.package(repository / "packages" / "alpha", "alpha")
        single = self.package(self.checkout(), "gamma")
        named = extension_set([repository, single])
        self.assertEqual(
            named["HQ_LOCAL_PLUGINS"],
            "example_alpha.plugin:plugin,example_beta.plugin:plugin,example_gamma.plugin:plugin",
        )
        for root in (alpha, beta, single):
            self.assertIn(str(root.resolve() / "src"), named["HQ_LOCAL_PYTHONPATH"])

    def test_a_checkout_with_no_package_is_refused(self):
        with self.assertRaises(SystemExit):
            extension_set([self.checkout()])

    def test_a_package_whose_manifest_disagrees_with_it_is_refused(self):
        root = self.package(self.checkout(), "alpha")
        (root / "pyproject.toml").write_text('[project]\nname = "example-other"\n')
        with self.assertRaises(SystemExit):
            extension_set([root])

    def test_a_value_the_environment_holds_wins_over_the_file_and_the_file_names_the_rest(self):
        from tools.dev.extension_set import write

        project = self.checkout()
        empty = project / "global.toml"
        empty.write_text("")
        written = {"HQ_LOCAL_PYTHONPATH": "/srv/example/src", "HQ_LOCAL_PLUGINS": "example_alpha.plugin:plugin"}
        isolated = {
            **os.environ,
            **trusted_mise(project, project / "state"),
            "MISE_CEILING_PATHS": str(project.parent),
            "MISE_GLOBAL_CONFIG_FILE": str(empty),
            "MISE_SYSTEM_CONFIG_FILE": str(empty),
        }
        isolated.pop("HQ_LOCAL_PYTHONPATH", None)
        isolated.pop("HQ_LOCAL_PLUGINS", None)
        with mock.patch.dict(os.environ, isolated, clear=True):
            write(project / "mise.local.toml", written)

        def resolved(**given: str) -> dict[str, str]:
            done = subprocess.run(
                ["mise", "-C", str(project), "env", "--json"],
                env={**isolated, **given},
                capture_output=True,
                text=True,
                check=True,
            )
            return {name: json.loads(done.stdout)[name] for name in written}

        self.assertEqual(resolved(), written)
        chosen = "example_beta.plugin:plugin"
        self.assertEqual(resolved(HQ_LOCAL_PLUGINS=chosen), {**written, "HQ_LOCAL_PLUGINS": chosen})


class CoordinatedBranchTests(SimpleTestCase):
    """A host tree landing on a branch its extension repository also carries composes that branch, as CI does."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name).resolve()
        snapshots = mock.patch("tools.dev.extension_set.SNAPSHOTS", self.work / "snapshots")
        snapshots.start()
        self.addCleanup(snapshots.stop)
        # The host speaks API 2 on main and on pass/x; the tree asked is a worker's branch made from pass/x.
        self.host = self.work / "host"
        (self.host / "hq/platform/application").mkdir(parents=True)
        self.git(self.host, "init", "-q", "-b", "main")
        self.commit(self.host, "hq/platform/application/plugins.py", "PLUGIN_API_VERSION = 2\n")
        self.git(self.host, "remote", "add", "origin", str(self.work / "remote"))
        self.publish("main")
        self.git(self.host, "switch", "-q", "-c", "pass/x")
        self.commit(self.host, "notes.txt", "coordinated\n")
        self.publish("pass/x")
        self.git(self.host, "switch", "-q", "-c", "worker")
        # The checkout named stands on main at API 1, and no commit of its history declares API 2.
        self.extensions = self.work / "extensions"
        self.extensions.mkdir()
        self.git(self.extensions, "init", "-q", "-b", "main")
        self.commit(self.extensions, "packages/alpha/pyproject.toml", '[project]\nname = "example-alpha"\n')
        self.declare(self.extensions, 1, "main")
        self.git(self.extensions, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.git(self.extensions, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git(self.extensions, "branch", "pass/x")
        self.coordinated = self.work / "coordinated"
        self.git(self.extensions, "worktree", "add", "-q", str(self.coordinated), "pass/x")
        self.declare(self.coordinated, 2, "branch")
        self.environ = {
            "HQ_LOCAL_PLUGINS": "example_alpha.plugin:plugin",
            "HQ_LOCAL_PYTHONPATH": str(self.extensions / "packages/alpha/src"),
        }

    @staticmethod
    def git(root: Path, *args: str) -> str:
        isolated = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        done = subprocess.run(["git", "-C", str(root), *args], env=isolated, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def publish(self, branch: str) -> None:
        """``branch`` of the host, pushed: tracking its remote one, as a branch a worktree is made from does."""

        self.git(self.host, "update-ref", f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")
        self.git(self.host, "branch", "-q", f"--set-upstream-to=origin/{branch}", branch)

    def commit(self, root: Path, path: str, text: str) -> None:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        self.git(root, "add", "-A")
        self.git(root, "commit", "-q", "--no-verify", "-m", path)

    def declare(self, root: Path, api: int, word: str) -> None:
        self.commit(
            root,
            "packages/alpha/src/example_alpha/plugin.py",
            f'# {word}\nplugin = PluginManifest(id="example.alpha", api_version={api})\n',
        )

    def picked(self):
        from tools.dev.extension_set import for_tree

        return for_tree(self.host, environ=self.environ)

    def imported(self, source: str) -> str:
        return (Path(source) / "example_alpha" / "plugin.py").read_text()

    def test_the_worktree_on_the_branch_is_composed_as_it_stands(self):
        manifest = self.coordinated / "packages/alpha/src/example_alpha/plugin.py"
        manifest.write_text(f"# uncommitted\n{manifest.read_text()}")
        picked = self.picked()
        self.assertEqual(picked.sources, (str(self.coordinated / "packages/alpha/src"),))
        self.assertIn("# uncommitted", self.imported(picked.sources[0]))
        self.assertIn("pass/x", picked.said)
        self.assertEqual(picked.stood, ((str(self.extensions), str(self.coordinated)),))
        head = self.git(self.coordinated, "rev-parse", "HEAD")
        self.assertEqual(picked.commits, (f"extensions at {head[:12]} with uncommitted changes",))

    def test_a_branch_no_worktree_holds_is_composed_at_its_commit(self):
        self.git(self.extensions, "worktree", "remove", "--force", str(self.coordinated))
        picked = self.picked()
        self.assertEqual(len(picked.sources), 1)
        self.assertIn("# branch", self.imported(picked.sources[0]))
        self.assertIn("pass/x", picked.said)
        self.assertEqual(picked.at, ((str(self.extensions), self.git(self.extensions, "rev-parse", "pass/x")),))

    def test_a_worktree_named_on_the_command_line_is_composed_as_it_stands(self):
        chosen = self.work / "chosen"
        self.git(self.extensions, "worktree", "add", "-q", "-b", "pass/y", str(chosen), "main")
        self.declare(chosen, 2, "chosen")
        self.environ["HQ_LOCAL_PYTHONPATH"] = str(chosen / "packages/alpha/src")
        picked = self.picked()
        self.assertEqual(picked.sources, (str(chosen / "packages/alpha/src"),))
        self.assertNotIn("pass/x", picked.said)

    def test_the_tree_a_gate_was_sent_composes_the_set_it_was_sent_with_as_it_stands(self):
        # The second machine's copy: detached, beside the extension tree the sender picked, at another API.
        self.git(self.host, "switch", "-q", "--detach", "pass/x")
        self.environ["HQ_GATE_SENT"] = self.git(self.host, "rev-parse", "HEAD^{tree}")
        picked = self.picked()
        self.assertEqual(picked.sources, (str(self.extensions / "packages/alpha/src"),))
        self.assertEqual(picked.plugins, ("example_alpha.plugin:plugin",))
        self.assertEqual(picked.commits, (f"extensions at {self.git(self.extensions, 'rev-parse', 'HEAD')[:12]}",))

    def test_a_pushed_branch_composes_the_branch_of_its_own_name_or_the_default(self):
        # A pull request's head made from pass/x, so pass/x is the host branch it is nearest.
        self.git(self.host, "switch", "-q", "-c", "fix/y", "pass/x")
        self.publish("fix/y")
        picked = self.picked()
        self.assertNotIn("pass/x", picked.said)
        self.assertFalse(any(source.startswith(str(self.coordinated)) for source in picked.sources))
        self.git(self.extensions, "branch", "fix/y", "pass/x")
        picked = self.picked()
        self.assertIn("fix/y", picked.said)
        self.assertEqual(picked.at, ((str(self.extensions), self.git(self.extensions, "rev-parse", "fix/y")),))

    def test_a_tree_landing_on_the_default_branch_or_detached_keeps_the_named_set(self):
        for switch in (("-c", "from-main", "main"), ("--detach", "pass/x")):
            with self.subTest(switch=switch):
                self.git(self.host, "switch", "-q", *switch)
                picked = self.picked()
                self.assertNotIn("pass/x", picked.said)
                self.assertFalse(any(source.startswith(str(self.coordinated)) for source in picked.sources))

    def test_a_tree_lands_as_the_branch_it_was_made_from_is_pushed_never_on_a_stale_nearer_name(self):
        # Made from pass/z, a commit past pass/x and pushed as pass/w: its pull request names pass/w, never
        # pass/x, the stale extension branch whose name a host branch shares.
        self.git(self.host, "switch", "-q", "-c", "pass/z", "pass/x")
        self.commit(self.host, "notes.txt", "next\n")
        self.git(self.host, "update-ref", "refs/remotes/origin/pass/w", "HEAD")
        self.git(self.host, "branch", "-q", "--set-upstream-to=origin/pass/w")
        self.git(self.host, "switch", "-q", "-c", "made-from-z")
        self.git(self.extensions, "branch", "pass/w", "pass/x")
        picked = self.picked()
        self.assertIn("pass/w", picked.said)
        self.assertEqual(picked.at, ((str(self.extensions), self.git(self.extensions, "rev-parse", "pass/w")),))
        # With no extension branch of that name, the set is composed as named, as CI composes the default's.
        self.git(self.extensions, "branch", "-D", "pass/w")
        self.declare(self.extensions, 2, "main")
        self.assertEqual(self.picked().sources, (str(self.extensions / "packages/alpha/src"),))

    def test_another_worktrees_branch_is_never_landed_on_however_near(self):
        # Another worker's branch, made from pass/x as this one was and a commit along it, while pass/x moved
        # on by two, beside its own extension worktree.
        self.git(self.host, "branch", "sibling")
        for branch, notes in (("sibling", ("own",)), ("pass/x", ("landed", "landed again"))):
            self.git(self.host, "switch", "-q", branch)
            for note in notes:
                self.commit(self.host, "notes.txt", f"{note}\n")
        self.git(self.host, "switch", "-q", "worker")
        sibling = self.work / "sibling"
        self.git(self.extensions, "worktree", "add", "-q", "-b", "sibling", str(sibling), "pass/x")
        self.declare(sibling, 2, "sibling")
        self.assertEqual(self.picked().sources, (str(self.coordinated / "packages/alpha/src"),))

    def test_a_checkout_behind_its_upstream_is_said_with_the_command_that_brings_it_up(self):
        from tools.dev.extension_set import behind

        remote = self.work / "extensions.git"
        self.git(self.work, "init", "-q", "--bare", str(remote))
        self.git(self.extensions, "remote", "add", "origin", str(remote))
        self.git(self.extensions, "push", "-q", "-u", "origin", "main")
        self.assertIsNone(behind(self.extensions))
        # Merged upstream after this checkout last fetched, as a pull request merged on GitHub is.
        self.declare(self.extensions, 2, "merged")
        self.git(self.extensions, "push", "-q", "origin", "main")
        self.git(self.extensions, "reset", "-q", "--hard", "HEAD~1")
        self.git(self.extensions, "update-ref", "refs/remotes/origin/main", "HEAD")
        head = self.git(self.extensions, "rev-parse", "HEAD")
        said = behind(self.extensions)
        self.assertIn("1 behind origin/main", said)
        self.assertNotIn("last fetched", said)
        self.assertIn(f"git -C '{self.extensions}' pull --ff-only", said)
        self.assertEqual(self.git(self.extensions, "rev-parse", "HEAD"), head)
        self.git(self.extensions, "remote", "set-url", "origin", str(self.work / "unreachable.git"))
        self.assertIn("1 behind origin/main, as last fetched", behind(self.extensions))
