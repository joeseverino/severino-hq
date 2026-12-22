"""What a gate sent to the second machine is asked for there: its arguments as they were typed, on a HEAD that is the sender's."""

import io
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from tools.gate import chain, remote
from tools.gate.tests.base import fixture_git
from tools.gate.tree import working_tree


class RunThereTests(SimpleTestCase):
    def test_a_negated_flag_arrives_distinct_from_an_omitted_one(self):
        spec = {"flags": [{"name": "example", "long": ["example"], "negate": "--no-example"}], "args": []}
        self.assertEqual(remote.words(spec, {"example": "false"}), ["--no-example"])
        self.assertEqual(remote.words(spec, {"example": "true"}), ["--example"])
        self.assertEqual(remote.words(spec, {}), [])

    def asked_there(self, task: str, sent: remote.Sent) -> list[str]:
        """The words the shell on the second machine runs for ``task`` sent as ``sent``."""

        started = mock.Mock(stdout=io.BytesIO(b""), stdin=None)
        started.wait.return_value = 0
        with (
            mock.patch.object(remote, "send", return_value=sent),
            mock.patch.object(remote, "push"),
            mock.patch.object(subprocess, "Popen", return_value=started) as popen,
            mock.patch("sys.stderr", io.StringIO()),
            self.assertRaises(remote.RefError),
        ):
            remote.run_there(task, "example-host", "/srv/example", {}, lambda where: None)

        (command,) = popen.call_args.args
        host = command.index("example-host")
        # ssh joins the words after the host with spaces, and the shell there splits that line again.
        return shlex.split(" ".join(command[host + 1 :]))

    def test_every_run_there_is_handed_the_released_commit(self):
        sent = remote.Sent("tree", "commit", "head", [], "example-run", None, "", [], released="b" * 40)
        self.assertIn(f"HQ_GATE_RELEASED={'b' * 40}", self.asked_there("test", sent))

    def test_an_argument_holding_a_space_arrives_whole(self):
        typed = ["--device", "iPhone 17 Pro", "api/docs"]
        sent = remote.Sent("tree", "commit", "head", typed, "example-run", None, "", [])
        self.assertEqual(self.asked_there("dev:look", sent)[-len(typed) :], typed)

    def test_a_fast_run_there_is_handed_the_record_the_sender_chose_or_none(self):
        """The runner reads only the record named to it, so one the sender did not choose is never read there."""

        for record in ("a" * 40, ""):
            with self.subTest(record=record):
                sent = remote.Sent("tree", "commit", "head", [], "example-run", None, "", [], record)
                handed = [word for word in self.asked_there("fast", sent) if word.startswith("HQ_GATE_RECORD=")]
                self.assertEqual(handed, [f"HQ_GATE_RECORD={record}"])


class ReleasedThereTests(SimpleTestCase):
    def test_a_sent_run_reads_the_released_commit_it_was_handed_and_never_the_branch_there(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git = fixture_git(root)
        git("init", "-q", "-b", "main")
        for each in ("old", "released", "own"):
            git("commit", "-q", "--allow-empty", "-m", each)
        released = git("rev-parse", "HEAD^")
        git("switch", "-q", "--detach")
        git("branch", "-f", "main", "HEAD~2")
        handed = {chain.SENT: "a" * 40, "HQ_GATE_RELEASED": released}
        with mock.patch.object(chain, "ROOT", root):
            with mock.patch.dict(os.environ, handed):
                self.assertEqual(chain.released_fork(root), (released, released))
                self.assertEqual(chain.merge_base(None), released)
            with mock.patch.dict(os.environ, handed | {"HQ_GATE_RELEASED": ""}):
                for read in (lambda: chain.released_fork(root), lambda: chain.merge_base(None)):
                    self.assertRaisesRegex(SystemExit, "HQ_GATE_RELEASED", read)


class HostHalfTests(SimpleTestCase):
    def run_there(self, command: str) -> tuple[subprocess.CompletedProcess, dict[str, str], str, str]:
        """The host half's run of ``command`` on a fixture checkout's tree, a change of one file and one new
        file on its HEAD, with the same repository sent beside it as the extension checkout: what it printed,
        its environment, and the tree and HEAD sent."""

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkout = work / "checkout"
        checkout.mkdir()
        git = fixture_git(checkout)
        git("init", "-q")
        (checkout / ".gitignore").write_text("var/\n")
        (checkout / "sheet.css").write_text(".example { color: red; }\n")
        git("add", "-A")
        git("commit", "-q", "-m", "base")
        head = git("rev-parse", "HEAD")
        (checkout / "sheet.css").write_text(".example { color: blue; }\n")
        (checkout / "added.css").write_text(".added { color: red; }\n")
        tree = working_tree(checkout)
        commit = remote.gate_commit(checkout, tree)
        # The second machine's flock and setsid, which a Mac lacks, as the run there uses them.
        shims = work / "bin"
        shims.mkdir()
        for name, body in (("flock", "exit 0"), ("setsid", 'exec "$@"')):
            (shims / name).write_text(f"#!/bin/sh\n{body}\n")
            (shims / name).chmod(0o755)
        environment = os.environ | {
            "PATH": f"{shims}:{os.environ['PATH']}",
            "HOME": str(work),
            "XDG_CACHE_HOME": str(work / "cache"),
        }
        asked = ["example-run", "example-key", str(checkout), tree, commit, head, str(checkout), commit, head, ""]
        done = subprocess.run(
            # The line ssh hands the shell there, as the host half is sent.
            shlex.split(remote.host_half("example-host", "run", *asked, "sh", "-c", command)[-1]),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done, environment, tree, head

    def test_head_there_is_the_senders_with_the_rest_of_the_tree_uncommitted(self):
        """So a step that reads the change from HEAD (a look's catalog:<sheet>) reads the one it reads here,
        and the extension checkout sent beside it (here the same repository) names the commit it names here."""

        reads = 'for here in . "$PWD.ext"; do git -C "$here" rev-parse HEAD; git -C "$here" status --porcelain; done'
        done, _, _, head = self.run_there(reads)
        _, *said = done.stdout.splitlines()
        for there in (said[:3], said[3:]):
            self.assertEqual(there[0], head)
            self.assertEqual(sorted(there[1:]), [" M sheet.css", "?? added.css"])
