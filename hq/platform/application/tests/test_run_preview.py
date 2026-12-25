"""What a preview's page keeps of the log Ansible wrote (``run_preview``, ``run_pages.changes``)."""

from django.test import SimpleTestCase

from ..page_body import Readout, Section
from ..run_evidence import TaskOutcome
from ..run_pages import changes
from ..run_preview import MachinePreview

ADMITTED = "example-admit: admitted a8e5f85dc2d2"
LOG = f"""{ADMITTED}

PLAY [Each host's facts] ****

PLAY [No example hosts] ****
skipping: no hosts matched

PLAY [Each host's firewall] ****

TASK [host_firewall : Read what it holds] ****
included: /srv/example/held.yml for example-01

TASK [host_firewall : Say what it holds] ****
ok: [example-01] => {{"msg": "example rules"}}

PLAY [Every host's base] ****

TASK [host_hardening : Make the folders] ****
--- before
+++ after

changed: [example-02] => (item=/etc/example.d)

TASK [Ask the example service : now] ****
changed: [example-01 -> example-02(192.0.2.2)]
fatal: [example-01]: UNREACHABLE! => {{"msg": "No route"}}

TASK [host_hardening : Load the rules] ****
included: /srv/example/rules.yml for example-01

TASK [host_hardening : Make the folders] ****
failed: [example-01] (item=/etc/example.d) => {{"msg": "Denied"}}

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-01]

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-02 -> example-01]

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-01]

PLAY RECAP ****
example-01 : ok=2 changed=2

TASKS RECAP ****
host_hardening : Make the folders ---- 1.20s
"""
# What a run's record says of itself beside what its playbook wrote.
RAN = {
    "hosts": ["example-01"],
    **dict.fromkeys(("profile", "correlation", "worker", "lease_until", "expected"), ""),
    **dict.fromkeys(("events", "stated", "affected"), ()),
    **dict.fromkeys(("attempts", "matched"), 0),
}


def _page(log: str) -> Section:
    (section,) = changes({**RAN, "preview": [{"host": "example-01", "lines": log.splitlines()}]})
    return section


class RunPreviewTests(SimpleTestCase):
    def test_a_step_that_changed_something_or_failed_is_one_row_wherever_its_machines_reached_it(self):
        (play,) = MachinePreview(tuple(LOG.splitlines())).plays

        self.assertEqual(play.name, "Every host's base")
        self.assertEqual(
            [(step.name, step.outcome, step.machines, step.changes) for step in play.steps],
            [
                # Two machines reached it apart, and it failed on the second.
                ("Make the folders", TaskOutcome.FAILED, ("example-01",), True),
                # Words before a colon are a role's only where they are one word.
                ("Ask the example service : now", TaskOutcome.UNREACHABLE, ("example-01",), True),
                # Each machine's run of it changed one of them, then that one ran it again.
                ("Restart", TaskOutcome.CHANGED, ("example-01",), True),
                ("Restart", TaskOutcome.CHANGED, ("example-01",), True),
            ],
        )
        self.assertEqual(play.steps[0].went[TaskOutcome.CHANGED], ("example-02",))
        # A delegated task changed the machine it ran on.
        self.assertEqual(play.steps[1].went[TaskOutcome.CHANGED], ("example-02",))

    def test_every_line_of_the_log_is_still_on_the_page(self):
        wrote = MachinePreview(tuple(LOG.splitlines()))
        kept = "\n".join((wrote.around, *(step.text for step in wrote.steps), wrote.recap))

        lost = [line for line in LOG.splitlines() if line.strip() and line.removesuffix(" ****") not in kept]
        # A play that wrote nothing draws nothing, and the recap names itself.
        self.assertEqual(lost, ["PLAY [Each host's facts] ****", "PLAY RECAP ****"])
        # What changed nothing stands in order, each play's under its header.
        order = [line for line in wrote.around.splitlines() if line.startswith(("PLAY", "TASK", ADMITTED))]
        self.assertEqual(
            order,
            [
                ADMITTED,
                "PLAY [No example hosts]",
                "PLAY [Each host's firewall]",
                "TASK [host_firewall : Read what it holds]",
                "TASK [host_firewall : Say what it holds]",
                "PLAY [Every host's base]",
                "TASK [host_hardening : Load the rules]",
            ],
        )

    def test_what_stands_around_the_steps_is_folded_and_is_the_answer_where_the_run_stopped_before_any(self):
        folds = {body.heading: body.folded for body in _page(LOG).bodies if isinstance(body, Section)}
        (said,) = _page(f"{ADMITTED}\nERROR! example-02 is not in the inventory\n").bodies

        self.assertEqual(folds, {"Other output": True, "Recap": True})
        self.assertIsInstance(said, Readout)
        self.assertIn("not in the inventory", said.text)
