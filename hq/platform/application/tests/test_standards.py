from dataclasses import replace

from django.test import SimpleTestCase, TestCase, override_settings

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import connection

from .. import github_posture, supply_chain
from ..cadence_testing import controller_arrived
from ..checks import Break, Check, Reading, Standing
from ..connections import security as connection_security
from ..connections.catalog import connection_catalog
from ..containers import running as containers_running
from ..findings.model import Level
from ..findings.standard import Measured, Per, Standard
from ..findings.steps import Do, Yours
from ..inventory_testing import store
from ..posture import estate_posture
from ..request import standard as request_standard
from ..security import Capability, Principal, cli_principal
from ..standards import INTENDED, CheckResult, Measurement, measure
from ..tone import Tone

READER = Principal("test", "read", frozenset({Capability.READ}))


def _check(label, unmet, reading=None):
    found = reading or Reading.unavailable("Not read")
    return Check(id=label, label=label, test=lambda _subject: found, why="", fix=None, unmet=unmet)


class MeasureTests(SimpleTestCase):
    def test_a_mixed_measurement_names_what_fails_and_counts_what_was_not_read(self):
        measurement = Measurement(
            subject=None,
            results=(
                CheckResult(_check("Alerts on", "vulnerability alerts are off"), Reading.unmet()),
                CheckResult(_check("Main protected", "main is unprotected"), Reading.met()),
                CheckResult(_check("Secrets scanned", "secret scanning is off"), Reading.unmet()),
                CheckResult(_check("Plan feature", "the plan lacks it"), Reading.unavailable("Not offered")),
            ),
        )

        self.assertEqual(
            measurement.summary, "1 of 3 checks pass, 1 not read; vulnerability alerts are off, secret scanning is off"
        )

    def test_a_check_failed_on_purpose_is_by_design_and_one_not_read_is_never_by_design(self):
        standard = (
            _check("Port kept", "A host port is open", Reading.unmet()),
            _check("Plan feature", "The plan lacks it"),
        )

        found = measure(None, standard, {"Port kept": "It answers DNS.", "Plan feature": "Not offered."})

        self.assertEqual([result.state for result in found.results], [INTENDED, "unavailable"])
        self.assertEqual(found.unmet, ())

    def test_a_measurement_reads_in_its_worst_unmet_checks_tone(self):
        alerts = _check("Alerts on", "Alerts are off", Reading.unmet())
        port = _check("Port kept", "A host port is open", Reading.unmet())
        met = _check("Main protected", "Main is unprotected", Reading.met())

        def tone(*standard, **intended):
            return measure(None, standard, intended).tone

        self.assertEqual(
            (tone(alerts, met), tone(replace(alerts, serious=True), met), tone(port, met, **{"Port kept": "DNS."})),
            ("attention", "serious", "good"),
        )
        # One HQ does not hold itself to is shown quietly.
        (quiet,) = measure(None, (alerts,), enforced=False).results
        self.assertEqual(quiet.tone, "neutral")


class GapTests(SimpleTestCase):
    def test_a_page_notes_each_gap_no_row_of_the_queue_drawn_beside_it_raises(self):
        fix = Do("Turn the alerts on.", label="Turn the alerts on")
        measurement = Measurement(
            subject=None,
            results=(
                CheckResult(replace(_check("Alerts on", "Alerts are off"), fix=fix), Reading.unmet()),
                CheckResult(_check("Port kept", "A host port is open"), Reading.unmet(), "It answers DNS."),
                CheckResult(replace(_check("Only you", "Others have access"), serious=True), Reading.unmet()),
                CheckResult(replace(_check("Pinned", "Run by tag"), raised_by="example-unpinned"), Reading.unmet()),
                CheckResult(_check("Main protected", "Main is unprotected"), Reading.met()),
            ),
        )

        rows = measurement.notes(READER, {"example-unpinned"})

        self.assertEqual(
            [(row["title"], row["severity"]) for row in rows],
            [
                ("Others have access", "neutral"),
                ("Alerts are off", "neutral"),
                ("A host port is open by design", "good"),
            ],
        )
        self.assertEqual(rows[2]["gist"], "It answers DNS.")
        # Its fix is its row's step, and no rule the findings page lists raised it.
        self.assertIn(fix.text, str(rows[1]["steps"]))
        self.assertEqual((rows[1]["action"], rows[1]["url"]), ("", ""))
        self.assertIn(("Run by tag", "neutral"), [(row["title"], row["severity"]) for row in measurement.notes(READER)])


class RaisesTests(SimpleTestCase):
    """Each of a standard's checks a subject was read to fail, by check or by
    subject; one met, not read or failed on purpose raises nothing."""

    def test_each_way_a_standard_raises(self):
        drift, reach, unread, kept = (
            replace(_check(name, f"{name.title()} is off"), test=lambda said, name=name: said.get(name, Reading.met()))
            for name in ("drift", "reach", "unread", "kept")
        )
        reach = replace(reach, serious=True)
        checks = (drift, reach, unread, kept)
        not_read = Reading.unavailable("Not read")
        readings = {
            "alpha": {"drift": Reading.unmet(), "reach": Reading.unmet(), "unread": not_read},
            "beta": {"drift": Reading.unmet(), "kept": Reading.unmet(), "unread": not_read},
        }
        # Beta fails kept on purpose.
        measured = [
            Measured(measurement=measure(said, checks, {"kept": "On purpose."}), name=name, node=name, part=name)
            for name, said in readings.items()
        ]

        def raised(raises, held=checks):
            rule = Standard(
                name="example-standard",
                title="Example standard",
                levels=tuple(Level(tone, "a check is not met") for tone in Tone),
                checks=held,
                subjects=lambda _estate: measured,
                raises=raises,
                remedy=Yours(Do("Meet the check.", label="Meet the check"), "HQ does not change it."),
            ).rule()
            self.assertTrue(rule.gathered, "its rule reads beyond the projection")
            return {
                (found.subject, found.part): (found.said, found.severity, dict(found.evidence).get("Not met in"))
                for found in rule.says(rule.detect(None))
            }

        alpha = ("alpha", "alpha")
        cases = (
            (
                "by check",
                raised(Per.CHECK),
                {
                    ("", "drift"): ("Drift is off", Tone.ATTENTION, "alpha, beta"),
                    ("", "reach"): ("Reach is off", Tone.SERIOUS, "alpha"),
                },
            ),
            (
                "by subject",
                raised(Per.SUBJECT),
                {
                    alpha: ("alpha: Drift is off, reach is off", Tone.SERIOUS, None),
                    ("beta", "beta"): ("beta: Drift is off", Tone.ATTENTION, None),
                },
            ),
            ("only its checks", raised(Per.SUBJECT, (reach,)), {alpha: ("alpha: Reach is off", Tone.SERIOUS, None)}),
        )
        for policy, found, expected in cases:
            with self.subTest(policy):
                self.assertEqual(found, expected)


class ExamplesTests(TestCase):
    """Every standard decided from its subject alone, walked through its
    examples: the kept record meets every check, one nothing was read for
    fails none, each check's breaks fail it (and the checks a ``Break`` names)
    at its seriousness with its fix written out where the standard writes one,
    and each of its keeps meets it."""

    def test_every_example_of_every_standard(self):
        for examples in (
            containers_running.EXAMPLES,
            github_posture.EXAMPLES,
            supply_chain.EXAMPLES,
            connection_security.EXAMPLES,
            request_standard.EXAMPLES,
        ):

            def measured(record, examples=examples):
                with override_settings(SEVERINO_POSTURE="advanced", **record.get("settings", {})):
                    return measure(examples.subject(record), examples.checks)

            with self.subTest(kept=examples.checks[0].id):
                found = measured(examples.kept)
                self.assertEqual({result.state for result in found.results}, {Standing.MET})
            for record in examples.unread:
                with self.subTest(unread=record):
                    found = measured(record)
                    unread = [result for result in found.results if result.state == Standing.UNAVAILABLE]
                    self.assertEqual(found.unmet, ())
                    self.assertTrue(unread)
                    self.assertTrue(all(result.tone == Tone.NEUTRAL for result in unread))
            for check in examples.checks:
                for broken in check.breaks or ():
                    change, also = (broken.change, broken.also) if isinstance(broken, Break) else (broken, ())
                    with self.subTest(check=check.id, breaks=change):
                        record = examples.record(change)
                        unmet = measured(record).unmet
                        self.assertEqual(sorted(result.check.id for result in unmet), sorted((check.id, *also)))
                        (own,) = (result for result in unmet if result.check is check)
                        self.assertEqual(own.tone, Tone.SERIOUS if check.serious else Tone.ATTENTION)
                        if examples.fixed:
                            subject = examples.subject(record)
                            self.assertTrue(examples.fixed(subject, check), "its fix is written out, or why not")
                for change in check.keeps:
                    with self.subTest(check=check.id, keeps=change):
                        found = measured(examples.record(change))
                        self.assertEqual((found.state_of(check.id), found.unmet), (Standing.MET, ()))


class UnreadCheckTests(TestCase):
    def test_an_unread_check_says_which_cause_holds_it(self):
        connection("tailscale", "example-tailnet")
        cases = {
            "no controller has run": lambda: None,
            # Its heartbeat stands for the causes after it.
            "no read has arrived": controller_arrived,
            "the last read failed": lambda: store(
                "tailscale.policy", reachable=False, error="Tailscale refused the token."
            ),
            "the reading held no answer": lambda: store("tailscale.policy", {"record": "example"}),
        }
        said = {}
        for cause, arrange in cases.items():
            with self.subTest(cause=cause):
                ProviderInventory.objects.all().delete()
                arrange()
                results = estate_posture(connection_catalog(principal=cli_principal())).results
                (found,) = (each.reading for each in results if each.check.id == "tailnet-policy")

                self.assertEqual(found.standing, Standing.UNAVAILABLE)
                said[cause] = found.unread
        self.assertEqual(len(set(said.values())), len(cases), said)
        self.assertIn("Tailscale refused the token", said["the last read failed"])
