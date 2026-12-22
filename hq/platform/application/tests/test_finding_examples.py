"""Every finding rule walked through its examples (``finding_examples``)."""

from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from importlib import import_module
from itertools import zip_longest
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from django.db import transaction
from django.http import QueryDict
from django.test import TestCase, override_settings, tag

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.platform.core.testing import connection
from hq.platform.mcp.finding_actions import agent_finding

from .. import hq_self
from ..action_items import item_key
from ..action_links import READ_NOW_CAPABILITY, read_now_payload
from ..attention import finding_why, held_back
from ..dashboard import estate_rows, finding_rows, work_queue
from ..decisions import doing
from ..derivation_testing import frozen, uncached
from ..findings import derived, rules, rules_testing
from ..findings.derived import _estate, estate_findings, finding_key, read_gate, rule_of
from ..findings.model import Finding, FindingRule
from ..findings.rules import RULE_MODULES, rule_for
from ..findings.steps import Press
from ..host_sections import HOST_DOMAINS
from ..instances import rows_of
from ..inventory_testing import store
from ..plugin_testing import installed
from ..projection import projection_scope
from ..security import cli_principal
from ..tone import Tone
from ..topology_model import Topology
from .finding_examples import AT, Ago, Example, Examples, Raised, Stored

# Where the queue keeps a finding of a rule about the estate rather than a section's records.
ESTATE = "hq.infrastructure"
LOOPBACK = ("127.0.0.1", "::1")


def rule_modules() -> tuple[Any, ...]:
    """Every module that declares rules: the platform's, then each host section's its descriptor names."""

    sections = (descriptor for descriptor in HOST_DOMAINS if descriptor.integration.findings is not None)
    return (*RULE_MODULES, *(import_module(f"{descriptor.apps[0]}.findings") for descriptor in sections))


def examples_of(module: Any) -> tuple[Examples, ...]:
    """A platform rule module's examples beside the rest under ``finding_examples``, a section's in its own tests."""

    if not module.__name__.startswith("hq.platform.application."):
        return import_module(f"{module.__package__}.tests.finding_examples").EXAMPLES
    path = module.__name__.removeprefix("hq.platform.application.")
    return import_module(f"hq.platform.application.tests.finding_examples.{path}").EXAMPLES


def _written(value: Any) -> Any:
    if isinstance(value, Ago):
        return value.written()
    if isinstance(value, dict):
        return {key: _written(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_written(item) for item in value]
    return value


def _store(readings, *, failed: bool = False) -> None:
    for kind, reading in readings.items():
        records, fields = (reading.records, dict(reading.fields)) if isinstance(reading, Stored) else (reading, {})
        records = [_written(record) for record in records]
        if kind in OBSERVATIONS:
            kept, refused = OBSERVATIONS[kind].record.clean(records)
            assert not refused, f"the schema of {kind} refuses an example's record"
            records = kept
        if failed:
            records, fields = [], {**fields, "reachable": False, "error": "unreachable"}
        store(kind, *records, **fields)


def a_controller() -> None:
    """The controller every example's estate is read by, on its own machine."""

    connection("tailscale", "example-tailnet")


class Walked:
    """What one example's estate raises of its rule, read as every door reads
    it, and ``beside``, what every other rule raises there and the queue holds;
    ``unserved``, with every name in the map it is given serving no site."""

    def __init__(
        self,
        rule: FindingRule,
        example: Example,
        *,
        failed: bool = False,
        raising: Exception | None = None,
        unserved: Topology | None = None,
        beside: bool = False,
    ):
        a_controller()
        _store(example.readings, failed=failed)
        with (
            _entered(example.given() if example.given else None),
            override_settings(**example.settings, **({"SEVERINO_STRICT_PRINT": False} if raising else {})),
            rules_testing.raising(rule, raising) if raising else nullcontext(),
            mock.patch.object(derived, "derive_topology", return_value=_serving_nothing(unserved))
            if unserved
            else nullcontext(),
            uncached(),
            projection_scope(),
        ):
            # The operator the queue reads as, so the queue is answered from
            # the findings read here rather than deriving them again.
            operator = cli_principal()
            hq_self.host_addresses.return_value = frozenset({*LOOPBACK, *example.hq_at})
            # Derived first, as a page derives them, so what the rule reads is
            # read inside the derivation that keeps it, where words copied
            # into fixed text are refused, rather than served it ready-made.
            self.every: tuple[Finding, ...] = estate_findings(principal=operator) if beside else ()
            self.found: tuple[Finding, ...] = estate_findings(principal=operator, rule=rule.name)
            self.topology = derived.derive_topology(principal=operator)
            self.detected = rule.detect(_estate(self.topology, operator))
            # An item's own key, and each of what it says beneath it.
            queue = work_queue() if beside else ()
            self.queued = {each["key"] for item in queue for each in (item, *item["consequences"])}
        self.subjects = {node.id: node for node in self.topology.nodes}


def _serving_nothing(topology: Topology) -> Topology:
    """``topology``, each name in it one nothing HQ knows answers at and no visitor reached."""

    from ..findings.model import NAME_KINDS

    return replace(
        topology,
        nodes=tuple(
            replace(node, answers=False, pageviews=None) if node.kind in NAME_KINDS else node for node in topology.nodes
        ),
    )


def _entered(held: object) -> AbstractContextManager[object]:
    """What ``given`` returned, where it is what the estate is read inside."""

    return held if isinstance(held, AbstractContextManager) else nullcontext()


def said(finding: Finding, raised: Raised | None = None) -> tuple[Any, ...]:
    """What ``finding`` says, in the terms ``raised`` states it in: its
    reason, evidence, steps and lead only where ``raised`` names them."""

    told = tuple(step for step in finding.steps if not isinstance(step, Press))
    presses = tuple(press.capability or press.label for press in finding.presses)
    return (
        finding.said,
        finding.said_here,
        finding.severity,
        str(finding.gist) if raised is None or raised.gist is not None else None,
        presses,
        # A fact that links its record is stated by its words.
        tuple((label, str(value)) for label, value in finding.evidence)
        if raised is None or raised.evidence is not None
        else None,
        told if raised is None or raised.steps is not None else None,
        finding.no_help_reason if raised is None or raised.reason is not None else None,
        (finding.primary.label, finding.primary.url) if finding.primary and raised and raised.primary else None,
        finding.subject_link.url if finding.subject_link and raised and raised.opens else None,
        finding.look_into if raised and raised.look_into else None,
        finding.notice.written if finding.notice else None,
        doing(finding_rows("example", "Example", (finding,), rows_of((finding,)))[0])
        if raised and raised.asks
        else None,
    )


def stated(rule: FindingRule, raised: Raised) -> tuple[Any, ...]:
    """What an example says a finding says, its rule's severity where it leaves it out."""

    return (
        raised.said,
        raised.here,
        raised.severity or rule.severity,
        raised.gist,
        raised.presses,
        raised.evidence,
        raised.steps,
        raised.reason,
        raised.primary,
        raised.opens,
        raised.look_into,
        raised.notice,
        raised.asks,
    )


@tag("walk")
class EveryRuleTests(TestCase):
    """Each rule raises what its examples say and nothing where they say
    nothing, and each finding it raises keeps every finding's promises: in
    title order, at a severity its rule declares a bar for, with a step to
    take and something to open or press, a read gate derived from what it is
    about, a row in the queue, and nothing raised of a reading that failed
    that the reading would not raise, as if a failure read as nothing there."""

    def setUp(self):
        self.enterContext(frozen(AT))
        # An example states its whole estate, so no extension the suite
        # composes adds to what a rule reads.
        self.enterContext(installed(alone=True))
        # Where HQ answers, set by each walk: one patch for them all, since
        # ending one reads every module for a copy of it.
        self.enterContext(mock.patch.object(hq_self, "host_addresses"))

    def test_every_rule_module_declares_examples_of_each_of_its_rules(self):
        for module in rule_modules():
            with self.subTest(module=module.__name__):
                self.assertEqual(
                    [examples.rule for examples in examples_of(module)], [rule.name for rule in module.RULES]
                )

    def test_every_example_of_every_rule(self):
        walked_beside = quieted = False
        for module in rule_modules():
            # As HQ composes it: raised under the section that declares it.
            rules = {rule.name: rule_for(rule.name) for rule in module.RULES}
            for examples in examples_of(module):
                rule = rules[examples.rule]
                # What it raises of a reading that failed, where that is what it is about.
                of_failure = {raised.said for example in examples.fires if _fails(example) for raised in example.raises}
                beside: tuple[int, Example, set[str]] | None = None
                for index, example in enumerate((*examples.fires, *examples.quiet)):
                    fires = index < len(examples.fires)
                    with self.subTest(rule=rule.name, example=index), transaction.atomic():
                        walked = self._walk(rule, example, beside=fires)
                        others = _others(rule, walked.every)
                        transaction.set_rollback(True)
                    if fires:
                        with self.subTest(rule=rule.name, example=index, names="unserved"), transaction.atomic():
                            quieted |= self._walk_unserved(rule, example, walked)
                            transaction.set_rollback(True)
                    if fires and (beside is None or len(others) > len(beside[2])):
                        beside = (index, example, others)
                if beside is not None:
                    with self.subTest(rule=rule.name, example=beside[0], detector="raises"), transaction.atomic():
                        self._walk_raising(rule, beside[1], beside[2])
                        transaction.set_rollback(True)
                    walked_beside |= bool(beside[2])
                    if example.readings and not _fails(example):
                        with self.subTest(rule=rule.name, example=index, readings="failed"), transaction.atomic():
                            walked = Walked(rule, example, failed=True)
                            transaction.set_rollback(True)
                            self.assertLessEqual(
                                {finding.said for finding in walked.found},
                                of_failure | {raised.said for raised in example.raises},
                                "a reading that failed raises nothing it would not raise read, but what it "
                                "raises of the failure",
                            )
        self.assertTrue(walked_beside, "some rule raises beside another rule's findings")
        self.assertTrue(quieted, "some rule's finding about a name is quiet once the name serves nothing")

    def _walk_unserved(self, rule: FindingRule, example: Example, served: Walked) -> bool:
        """``example`` walked again with every name in it serving no site: a
        finding about one of them stands only where its rule stands on such
        a name, and every other finding stands as it did. Whether a finding
        about a name went quiet."""

        from ..findings.model import NAME_KINDS

        about_names = {
            finding.said
            for finding in served.found
            if (node := served.subjects.get(finding.subject)) is not None and node.kind in NAME_KINDS
        }
        quiet = set() if rule.unserved_names else about_names
        walked = Walked(rule, example, unserved=served.topology)
        self.assertEqual(
            {finding.said for finding in walked.found},
            {finding.said for finding in served.found} - quiet,
            "a finding about a name that serves nothing stands only where its rule says it stands on one",
        )
        return bool(quiet)

    def test_a_check_that_raises_fails_where_a_developer_sees_it(self):
        error = RuntimeError("An example check raised.")
        with rules_testing.raising(rules.RULES[0], error), uncached(), self.assertRaises(RuntimeError) as raised:
            estate_findings(principal=cli_principal())
        self.assertIs(raised.exception, error)

    def _walk_raising(self, rule: FindingRule, example: Example, others: set[str]) -> None:
        """``rule``'s detector raising in the example of it beside the most
        other findings: its own finding in place of its findings, logged with
        the error, and every other rule's findings standing."""

        error = RuntimeError("An example check raised.")
        with self.assertLogs("severino.print", "ERROR") as logged:
            walked = Walked(rule, example, raising=error, beside=True)
        self.assertIs(logged.records[0].exc_info[1], error, "the error is logged with its traceback")
        if (failed := rule_for("check-could-not-run")) is None:
            self.fail("HQ declares the rule a check that could not run is told under")
        self.assertEqual(
            [(finding.rule, finding.said) for finding in walked.found],
            [("check-could-not-run", f"{rule.title} not checked")],
        )
        self.assertLessEqual(others, _others(rule, walked.every), "every other rule's findings stand")
        self._keeps_promises(failed, walked, walked.found)

    def _walk(self, rule: FindingRule, example: Example, *, beside: bool) -> Walked:
        walked = Walked(rule, example, beside=beside)
        titles = [finding.said for finding in walked.detected]
        self.assertEqual(titles, sorted(titles), "its detector raises in the order of its lines")
        found = sorted(walked.found, key=lambda finding: finding.said)
        self.assertEqual(
            [said(finding, raised) if finding else None for finding, raised in zip_longest(found, example.raises)],
            [stated(rule, raised) for raised in example.raises],
            "it raised, as an example states it:\n" + "\n".join(_as_example(rule, finding) for finding in found),
        )
        standing = {finding_key(finding): finding for finding in walked.every}
        causes = {finding_key(each): finding for finding in walked.every for each in finding.consequences}
        for finding, raised in zip(found, example.raises, strict=True):
            key = finding_key(finding)
            self.assertEqual(
                tuple(each.said for each in standing[key].consequences) if key in standing else (),
                raised.beneath,
                "what follows from it is said beneath it",
            )
            self.assertFalse(key in standing and key in causes, "a consequence never stands beside its cause")
        self._keeps_promises(rule, walked, found)
        return walked

    def _keeps_promises(self, rule: FindingRule, walked: Walked, found: Iterable[Finding]) -> None:
        causes = {finding_key(each): finding for finding in walked.every for each in finding.consequences}
        standing = {finding_key(finding) for finding in walked.every}
        for finding in found:
            self.assertIn(finding.severity, rule.bars)
            self.assertIn(rule.bars[finding.severity].lower(), finding_why(finding, rule).lower())
            self.assertTrue(finding.steps, "it leaves a step to take")
            self.assertTrue(
                finding.presses or finding.subject or finding.subject_link or finding.primary,
                "it has something to press or a page to open",
            )
            # An agent reading it is answered each command it offers as that
            # command's call, with why it would be refused now.
            self.assertLessEqual(
                {(press.capability, press.refusal) for press in finding.presses if press.capability},
                {
                    (step["call"]["arguments"]["name"], step["refusal"])
                    for step in agent_finding(finding)["steps"]
                    if step["kind"] == "press"
                },
            )
            for press in finding.presses:
                if press.capability == READ_NOW_CAPABILITY:
                    self.assertEqual(press.method, "POST", "reading again is a post, never the command's form")
                    self.assertTrue(read_now_payload(QueryDict(urlsplit(press.url).query)), "it reads what it rests on")
            gate = read_gate(finding, walked.subjects.get(finding.subject))
            self.assertIsNotNone(gate, "its read gate is derived from what it is about")
            self.assertEqual(finding.read_capabilities, gate)
            if finding.scope:
                self.assertEqual(
                    getattr(finding.read_now, "kinds", ()),
                    (finding.scope,),
                    "a claim about a kind asks to read it again",
                )
            # One that follows from another is queued as its cause's item, and
            # one standing is queued exactly when every page draws it as asking
            # someone to act, but where it is held back, which its row says.
            item = causes.get(finding_key(finding), finding)
            if finding_key(item) not in standing:
                continue
            row = estate_rows((item,))[0]
            status, why = Tone(row["status"]), held_back(item)
            self.assertEqual(
                item_key(_section(item), finding_key(item)) in walked.queued,
                status.acted_on and not why,
                f"queued exactly when its row, drawn {status}, asks someone to act and is held back by nothing",
            )
            self.assertEqual(why in {fact["value"] for fact in row["facts"]}, bool(why), "its row says why it waits")


def _others(rule: FindingRule, every: Iterable[Finding]) -> set[str]:
    """The key of each finding in ``every``, and each said beneath one, that ``rule`` did not raise."""

    keys = (finding_key(each) for finding in every for each in (finding, *finding.consequences))
    return {key for key in keys if rule_of(key) not in (rule.name, "check-could-not-run")}


def _section(finding: Finding) -> str:
    """Where the queue keeps ``finding``: its rule's section, else the estate's."""

    declared = rule_for(finding.rule)
    return (declared.domain if declared else "") or ESTATE


def _fails(example: Example) -> bool:
    """Whether the example is itself of a reading that failed."""

    return any(
        isinstance(reading, Stored) and (reading.fields.get("reachable") is False or reading.fields.get("error"))
        for reading in example.readings.values()
    )


def _as_example(rule: FindingRule, finding: Finding) -> str:
    """``finding`` written as the ``Raised`` an example states, leaving out what its rule says."""

    said = repr(finding.said) if finding.said == finding.said_here else repr((finding.said, finding.said_here))
    parts = [f"said={finding.said!r}, here={finding.said_here!r}"]
    if finding.severity != rule.severity:
        parts.append(f"severity=Tone.{Tone(finding.severity).name}")
    if presses := tuple(press.capability or press.label for press in finding.presses):
        parts.append(f"presses={presses!r}")
    if finding.notice:
        parts.append(f"notice={finding.notice.written!r}")
    return f"Raised({', '.join(parts)})," if len(parts) > 1 else f"{said},"
