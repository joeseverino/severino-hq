"""What the pipeline claims of what it ships, held to the step that produces it: an
admission's evidence, and the scan of what a release signs."""

import json
import re

from django.test import SimpleTestCase, tag

from .test_pipeline import (
    ADMIT,
    ROOT,
    code,
    composite_actions,
    every_step,
    jobs,
    load,
    script,
    steps,
    uses,
    workflow,
    workflows,
)


@tag("source")
class AdmissionEvidenceTests(SimpleTestCase):
    """The admission's evidence. It reads YAML, so it stays out of
    test_plugins, which an extension's plugin check runs without PyYAML."""

    def test_every_evidence_id_the_policy_requires_has_a_step_that_produces_it(self):
        """Cordon's evidence step marks every id the policy lists as passed.

        So an id is true only because the step producing it ran and passed
        first: in the admission action, before the step that signs, or in
        `plugin-checks.yml`, the job an extension's admission needs. Each id
        names its producer here, by job and step id.
        """

        action = load(ROOT / ".github" / "actions" / "admit-plugin" / "action.yml")["runs"]["steps"]
        checks = load(ROOT / ".github" / "workflows" / "plugin-checks.yml")["jobs"]
        produced_by = {
            "plugin-contract-tests": ("test", "plugin-checks"),
            "package-tests": ("test", "plugin-checks"),
            "secret-scan": ("secret-scan", None),
            "dependency-lock": (None, "dependency-lock"),
            "dependency-audit": (None, "dependency-audit"),
            "wheel-sbom": (None, "wheel-sbom"),
        }
        policy = json.loads((ROOT / "policy" / "plugin-admission-v1.json").read_text())
        self.assertEqual(sorted(policy["required_evidence"]), sorted(produced_by))
        signs = next(index for index, step in enumerate(action) if "cordon/admission/evidence" in step.get("run", ""))
        for evidence, (job, step_id) in produced_by.items():
            with self.subTest(evidence=evidence):
                if job is None:
                    ids = [step.get("id") for step in action]
                    self.assertIn(step_id, ids, "the admission action has no step of this id")
                    self.assertLess(ids.index(step_id), signs, "the step runs after the evidence is signed")
                    self.assertNotIn("if", action[ids.index(step_id)], "a skipped step produces nothing")
                    continue
                self.assertIn(job, checks, "plugin-checks.yml has no job of this name")
                if step_id is not None:
                    self.assertIn(step_id, [step.get("id") for step in checks[job]["steps"]])

    def test_the_sbom_an_admission_writes_is_the_one_it_signs_and_retains(self):
        admitting = every_step(ADMIT)
        (written,) = [
            re.search(r"--output-file (\S+)", script(step)) for step in admitting if step.get("id") == "wheel-sbom"
        ]
        assert written is not None, "the SBOM step names no output file"
        sbom = written.group(1)
        self.assertIn(f"--sbom {sbom}", "\n".join(script(step) for step in admitting))
        (retained,) = [step for step in admitting if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertIn(sbom, retained["with"]["path"].split())


@tag("source")
class ScannerTests(SimpleTestCase):
    """A scanner runs from mise.lock, as a task, never from a third party's action."""

    def test_the_extensions_secret_scan_is_the_hosts_task_at_the_workflows_own_commit(self):
        """An extension calls plugin-checks.yml at the host's main, so the scan
        it runs is the task beside that workflow, with gitleaks from that
        commit's mise.lock."""
        scan = jobs(workflow("plugin-checks.yml"))["secret-scan"]
        (host,) = [step for step in steps(scan) if step.get("with", {}).get("path") == "host"]
        self.assertEqual(host["with"]["ref"], "${{ job.workflow_sha }}")
        self.assertEqual(host["with"]["repository"], "${{ job.workflow_repository }}")
        (tool,) = [step for step in steps(scan) if step.get("uses") == "./host/.github/actions/host-tool"]
        self.assertEqual(tool["with"]["tool"], "gitleaks")
        (run,) = [step for step in steps(scan) if "scan:secrets" in script(step)]
        self.assertIn('mise -C host run scan:secrets "$GITHUB_WORKSPACE"', script(run))

    def test_composes_scan_is_the_task_and_the_attested_sbom_is_the_file_it_scanned(self):
        """Compose scans through image:trivy, which runs the Trivy mise.lock
        checksums and writes each report to a file rather than the package
        table. Each image the release signs is scanned, and the SBOM attested
        for it is the one the vulnerability gate scanned; secrets in the image
        are a pass of their own."""
        compose_steps = [step for job in jobs(workflow("compose.yml")).values() for step in steps(job)]
        # Each image a step signs is handed to it as a variable of its own:
        # the release's, and a pull request's verified composition.
        shipped = {name for step in compose_steps if "cosign sign " in script(step) for name in step.get("env", {})}
        self.assertTrue(shipped)
        scanned = {
            image: sbom
            for step in compose_steps
            for image, sbom in re.findall(r'mise run image:trivy "\$(\w+)" --sbom (\S+)', script(step))
        }
        attested = {
            image: sbom
            for step in compose_steps
            if "cosign attest" in script(step)
            for sbom, image in re.findall(r'--predicate (\S+) "\$(\w+)"', script(step))
        }
        for image in shipped:
            with self.subTest(image=image):
                self.assertIn(image, scanned)
                self.assertEqual(attested.get(image), scanned[image])
        for step in compose_steps:
            if "cosign attest" in script(step):
                self.assertNotIn("trivy ", script(step))
        # One command per line, its continuation lines joined to it.
        commands = re.sub(r"\\\n\s*", " ", code((ROOT / "mise-tasks" / "image" / "trivy").read_text())).splitlines()
        (sbom,) = [re.search(r"--output (\S+)", line)[1] for line in commands if "--format cyclonedx" in line]
        (gate,) = [line.split() for line in commands if line.lstrip().startswith("trivy sbom ")]
        self.assertIn("--exit-code", gate)
        # What it scans, its last argument before `||`, is the SBOM written.
        self.assertEqual(gate[gate.index("||") - 1], sbom)
        (secrets,) = [line for line in commands if "--scanners secret" in line]
        self.assertIn("--exit-code 1", secrets)

    def test_trivy_and_gitleaks_run_from_the_lock_never_their_vendors_action(self):
        for path in [*workflows(), *composite_actions()]:
            for action in uses(load(path)):
                with self.subTest(file=path.name, action=action):
                    self.assertFalse(action.startswith(("aquasecurity/", "gitleaks/")))
