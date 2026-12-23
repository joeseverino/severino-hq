"""A host tree composes the extension trees CI would compose for it, and never one its plugin API refuses."""

import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.dev.extension_set import at_commit, for_tree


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
        self.git(self.host, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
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
    def git(root: Path, *args: str, at: int | None = None) -> str:
        isolated = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            **({} if at is None else {"GIT_COMMITTER_DATE": f"@{at} +0000"}),
        }
        done = subprocess.run(["git", "-C", str(root), *args], env=isolated, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def publish(self, branch: str) -> None:
        """``branch`` of the host, pushed: tracking its remote one, as a branch a worktree is made from does."""

        self.git(self.host, "update-ref", f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")
        self.git(self.host, "branch", "-q", f"--set-upstream-to=origin/{branch}", branch)

    def commit(self, root: Path, path: str, text: str, at: int | None = None) -> None:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        self.git(root, "add", "-A")
        self.git(root, "commit", "-q", "--no-verify", "-m", path, at=at)

    def declare(self, root: Path, api: int, word: str, at: int | None = None) -> None:
        self.commit(
            root,
            "packages/alpha/src/example_alpha/plugin.py",
            f'# {word}\nplugin = PluginManifest(id="example.alpha", api_version={api})\n',
            at,
        )

    def picked(self):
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

    def test_a_package_at_another_api_is_composed_at_its_newest_commit_the_host_was_made_beside(self):
        self.git(self.host, "switch", "-q", "main")
        # Nothing of the host's stands past the tree asked yet.
        self.git(self.host, "update-ref", "-d", "refs/remotes/origin/pass/x")
        self.git(self.host, "branch", "-q", "-D", "pass/x", "worker")
        later = 4_000_000_000
        for api, word, at in ((2, "first", later), (2, "later", later + 200), (3, "bumped", later + 300)):
            self.declare(self.extensions, api, word, at)

        def host_speaks(api: int) -> None:
            (self.host / "hq/platform/application/plugins.py").write_text(f"PLUGIN_API_VERSION = {api}\n")

        host_speaks(3)
        self.assertEqual(self.picked().sources, (str(self.extensions / "packages/alpha/src"),))
        host_speaks(9)
        self.assertEqual(self.picked().sources, ())
        host_speaks(2)
        self.assertIn("# later", self.imported(self.picked().sources[0]))
        # The host moved on between the two commits at its API, so only the first was made against it.
        moved = self.git(self.host, "commit-tree", "-m", "on", "-p", "HEAD", "HEAD^{tree}", at=later + 100)
        self.git(self.host, "update-ref", "refs/heads/moved-on", moved)
        self.assertIn("# first", self.imported(self.picked().sources[0]))

    def test_a_released_host_is_composed_with_what_its_extensions_released(self):
        self.declare(self.extensions, 2, "released")
        self.git(self.extensions, "update-ref", "refs/remotes/origin/main", "HEAD")
        # The checkout goes on at the same API, using what the released host lacks.
        self.git(self.extensions, "switch", "-q", "-c", "ahead")
        self.declare(self.extensions, 2, "ahead")
        with mock.patch("tools.dev.extension_set.ROOT", self.host):
            picked = at_commit("origin/main", self.environ)
        self.assertIn("# released", self.imported(picked.sources[0]))
