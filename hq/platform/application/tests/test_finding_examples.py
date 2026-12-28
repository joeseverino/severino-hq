"""Every finding rule walked through its examples (``finding_examples``)."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from itertools import zip_longest
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from django.http import QueryDict
from django.test import override_settings, tag

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import WHOLE, StoredPart
from hq.platform.core.command_views import SAVES_BLANKS
from hq.platform.core.testing import SignedInTestCase

from ..action_links import READ_NOW_CAPABILITY, read_now_payload
from ..capabilities import capability_spec
from ..command_routes import command_url
from ..dashboard import composed_notifications, estate_rows, finding_rows
from ..decisions import doing
from ..derivation_testing import uncached
from ..findings import derived, rules, rules_testing
from ..findings.derived import _estate, estate_findings, finding_key, raised_findings, read_gate
from ..findings.model import Finding, FindingRule, rule_of
from ..findings.rules import rule_for
from ..findings.steps import OfferedPress
from ..markup_testing import Element, all_elements, text
from ..notification_sources import finding_why, held_back, standings_of
from ..notifications import item_key
from ..projection import projection_scope
from ..security import cli_principal
from ..tone import Tone
from ..topology_model import Topology
from ..workflow_contracts import ActionLink
from .finding_estates import as_examples_are, examples_of, rule_modules, standing
from .finding_examples import Example, Raised, Stored
from .finding_offers import every_door_offers_one_answer

# Where Notifications keeps a finding of a rule about the estate rather than a section's records.
INFRASTRUCTURE = "hq.infrastructure"
# Each consequence and the cause that is never raised without it, since what is read says both or neither.
TOGETHER = {("connection-not-answering", "connections-lost"), ("kind-never-swept", "controller-sweep-stale")}


class Walked:
    """What one example's estate raises of its rule, read as every door reads
    it, and ``beside``, what every other rule raises there and Notifications holds."""

    def __init__(self, rule: FindingRule, example: Example, *, beside: bool = False):
        # The operator Notifications reads as, so Notifications is answered from
        # the findings read here rather than deriving them again.
        operator = cli_principal()
        # Derived first, as a page derives them, so what the rule reads is
        # read inside the derivation that keeps it, where words copied
        # into fixed text are refused, rather than served it ready-made.
        self.every: tuple[Finding, ...] = estate_findings(principal=operator) if beside else ()
        self.found: tuple[Finding, ...] = estate_findings(principal=operator, rule=rule.name)
        self.topology = derived.derive_topology(principal=operator)
        self.raised: tuple[Finding, ...] = raised_findings(principal=operator, rule=rule.name)
        self.detected = rule.says(rule.detect(_estate(self.topology, operator)))
        # An item's own key, and each of what it says beneath it.
        notified = composed_notifications() if beside else ()
        self.queued = {each["key"] for item in notified for each in (item, *item["consequences"])}
        self.subjects = {node.id: node for node in self.topology.nodes}


@contextmanager
def walking(
    rule: FindingRule,
    example: Example,
    *,
    raising: Exception | None = None,
    unserved: Topology | None = None,
    beside: bool = False,
) -> Iterator[Walked]:
    """``example``'s estate, ``standing``, for the block to read what else it
    holds of the findings there from the one projection they were derived in;
    ``unserved``, with every name in the map it is given serving no site."""

    with (
        override_settings(**({"SEVERINO_STRICT_PRINT": False} if raising else {})),
        rules_testing.raising(rule, raising) if raising else nullcontext(),
        mock.patch.object(derived, "derive_topology", return_value=_serving_nothing(unserved))
        if unserved
        else nullcontext(),
        projection_scope(),
    ):
        yield Walked(rule, example, beside=beside)


def _serving_nothing(topology: Topology) -> Topology:
    """``topology``, each name in it one nothing HQ knows answers at and no visitor reached."""

    from ..findings.model import NAME_KINDS

    return replace(
        topology,
        nodes=tuple(
            replace(node, serves_site=False, pageviews=None) if node.kind in NAME_KINDS else node
            for node in topology.nodes
        ),
    )


def _unread(row: ProviderInventory) -> dict[str, dict[str, Any]]:
    """Each way a read of ``row``'s kind fails, as it is stored: at every
    connection, its last records kept; and at each one that listed these
    records and never answered before, while another answers with none."""

    listed_by = {str(record.get("connection_ref") or "") for record in row.records} or {""}
    refused = [
        StoredPart(
            part=WHOLE,
            connection_ref=ref or "example-second",
            scope="",
            refusal="",
            reason="unreachable",
            detail="",
        )
        for ref in sorted(listed_by)
    ]
    return {
        "every connection": {"reachable": False, "error": "unreachable"},
        "one connection": {"records": [], "refused_parts": refused},
    }


def said(finding: Finding, raised: Raised | None = None) -> tuple[Any, ...]:
    """What ``finding`` says, in the terms ``raised`` states it in: its
    reason, evidence, steps and lead only where ``raised`` names them."""

    told = tuple(step for step in finding.steps if not isinstance(step, OfferedPress))
    presses = tuple(press.capability or press.label for press in finding.offered)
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
        tuple(page.label for page in finding.pages if raised and page.label in raised.beside),
        finding.notice.written if finding.notice else None,
        doing(finding_rows("example", "Example", (finding,), standings_of((finding,)))[0])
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
        raised.beside,
        raised.notice,
        raised.asks,
    )


@tag("walk")
class EveryRuleTests(SignedInTestCase):
    """Each rule raises what its examples say and nothing where they say
    nothing, and each finding it raises keeps every finding's promises: in
    title order, at a severity its rule declares a bar for, with a step to
    take and something to open or press, each form a press opens ready to send,
    a read gate derived from what it is about, a row in Notifications, and nothing
    raised of a reading that failed that the reading would not raise, as if a
    failure read as nothing there."""

    def setUp(self):
        super().setUp()
        self.enterContext(as_examples_are())
        # Opening a form is no use of HQ here, which would shorten the sweeps an example states.
        self.enterContext(mock.patch("hq.platform.core.middleware.note_activity"))

    def test_every_rule_module_declares_examples_of_each_of_its_rules(self):
        for module in rule_modules():
            with self.subTest(module=module.__name__):
                self.assertEqual(
                    [examples.rule for examples in examples_of(module)], [rule.name for rule in module.RULES]
                )

    @tag("heavy")
    def test_every_example_of_every_rule(self):
        walked_beside = quieted = False
        self.kept_from = 0
        # Each cause a rule declares (``Follows``), by how some example shows it.
        shown: dict[str, set[tuple[str, str]]] = {"both": set(), "cause": set(), "consequence": set()}
        for module in rule_modules():
            # As HQ composes it: raised under the section that declares it.
            rules = {rule.name: rule_for(rule.name) for rule in module.RULES}
            for examples in examples_of(module):
                rule = rules[examples.rule]
                # What it raises of a reading that failed, where that is what it is about.
                of_failure = {raised.said for example in examples.fires if _fails(example) for raised in example.raises}
                spoke: set[str] = set()
                beside: tuple[int, Example, set[str]] | None = None
                for index, example in enumerate((*examples.fires, *examples.quiet), 1):
                    fires = index <= len(examples.fires)
                    with self.subTest(rule=rule.name, example=index), standing(example):
                        walked = self._walk(rule, example, beside=fires)
                        others = _others(rule, walked.every)
                        _show(shown, walked.every)
                        if fires:
                            with self.subTest(names="unserved"):
                                quieted |= self._walk_unserved(rule, example, walked)
                        spoke |= self._walk_unread(rule, walked, of_failure, examples.unread)
                    if fires and (beside is None or len(others) > len(beside[2])):
                        beside = (index, example, others)
                with self.subTest(rule=rule.name):
                    self.assertEqual(spoke, examples.unread, "each kind it is said to speak without, it speaks without")
                if beside is not None:
                    with self.subTest(rule=rule.name, example=beside[0], detector="raises"), standing(beside[1]):
                        self._walk_raising(rule, beside[1], beside[2])
                    walked_beside |= bool(beside[2])
        for way, seen in shown.items():
            with self.subTest(way=way):
                missing = _declared() - seen
                self.assertEqual(missing, TOGETHER if way == "cause" else set(), "an example shows each declared cause")
        self.assertTrue(walked_beside, "some rule raises beside another rule's findings")
        self.assertTrue(self.kept_from, "some reader is told a press is an operator's")
        self.assertTrue(quieted, "some rule's finding about a name is quiet once the name serves nothing")

    def _walk_unread(self, rule: FindingRule, read: Walked, of_failure: set[str], without: frozenset[str]) -> set[str]:
        """The standing estate walked again with each kind it holds unread in
        turn, each way a read fails (``_unread``): ``rule`` raises nothing it
        would not raise read, but what it raises of the failure. The kinds of
        ``without`` it raised something without."""

        spoke = set()
        held = ProviderInventory.objects.filter(connected=True, reachable=True)
        for row in tuple(held):
            stored = ProviderInventory.objects.filter(kind=row.kind)
            for way, failed in _unread(row).items():
                stored.update(**failed)
                found = {finding.said for finding in raised_findings(principal=cli_principal(), rule=rule.name)}
                stored.update(**{field: getattr(row, field) for field in failed})
                if not (new := found - {finding.said for finding in read.found}):
                    continue
                if row.kind in without:
                    spoke.add(row.kind)
                    continue
                with self.subTest(unread=row.kind, way=way):
                    self.assertLessEqual(new, of_failure, "a kind HQ could not read is never taken for nothing there")
        return spoke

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
        with walking(rule, example, unserved=served.topology) as walked:
            pass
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
        with (
            self.assertLogs("severino.print", "ERROR") as logged,
            walking(rule, example, raising=error, beside=True) as walked,
        ):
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
        with walking(rule, example, beside=beside) as walked:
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
        for raised in walked.raised:
            self.kept_from += every_door_offers_one_answer(self, raised)
        causes = {finding_key(each): finding for finding in walked.every for each in finding.consequences}
        standing = {finding_key(finding) for finding in walked.every}
        for finding in found:
            self.assertIn(finding.crossed.bar.lower(), finding_why(finding, rule).lower())
            self.assertTrue(finding.steps, "it leaves a step to take")
            self.assertTrue(
                finding.offered or finding.subject or finding.subject_link or finding.primary,
                "it has something to press or a page to open",
            )
            for press in finding.offered:
                if press.capability == READ_NOW_CAPABILITY:
                    self.assertEqual(press.method, "POST", "reading again is a post, never the command's form")
                    self.assertTrue(read_now_payload(QueryDict(urlsplit(press.url).query)), "it reads what it rests on")
                elif press.method == "GET":
                    self._opens_ready(press)
            gate = read_gate(finding, walked.subjects.get(finding.subject))
            self.assertIsNotNone(gate, "its read gate is derived from what it is about")
            self.assertEqual(finding.read_capabilities, gate)
            if finding.scope:
                self.assertEqual(
                    getattr(finding.read_now, "kinds", ()),
                    (finding.reads or finding.scope,),
                    "a claim about a kind asks to read it again",
                )
            # One that follows from another is queued as its cause's item, and
            # one standing is queued exactly when every page draws it as asking
            # someone to act, but where it is held back, which its row says.
            item = causes.get(finding_key(finding), finding)
            if finding_key(item) not in standing:
                continue
            row = estate_rows((item,), cli_principal())[0]
            status, why = Tone(row["tone"]), held_back(item)
            self.assertEqual(
                item_key(_section(item), finding_key(item)) in walked.queued,
                status.acted_on and not why,
                f"queued exactly when its row, drawn {status}, asks someone to act and is held back by nothing",
            )
            self.assertEqual(why in {fact["value"] for fact in row["evidence"]}, bool(why), "its row says why it waits")

    def _opens_ready(self, press: ActionLink) -> None:
        """What ``press`` opens holds its target, where it is its command's own
        form that takes one, and no warning that a blank field is saved."""

        page = self.client.get(press.url)
        spec = capability_spec(press.capability)
        named = {press.target} if spec and spec.target and press.url.startswith(command_url(spec.name)) else set()
        with self.subTest(form=press.url):
            self.assertEqual(page.status_code, 200)
            self.assertLessEqual(named, {each.attrs.get("value") for each in all_elements(page) if _is_target(each)})
            self.assertNotIn(SAVES_BLANKS, text(page))


def _is_target(element: Element) -> bool:
    """Whether ``element`` is a form's target as it opens: its field's text, or the option chosen in it."""

    if element.tag == "option":
        return "selected" in element.attrs and any(up.attrs.get("name") == "__target" for up in element.ancestors)
    return element.tag == "input" and element.attrs.get("name") == "__target"


def _others(rule: FindingRule, every: Iterable[Finding]) -> set[str]:
    """The key of each finding in ``every``, and each said beneath one, that ``rule`` did not raise."""

    keys = (finding_key(each) for finding in every for each in (finding, *finding.consequences))
    return {key for key in keys if rule_of(key) not in (rule.name, "check-could-not-run")}


def _declared() -> set[tuple[str, str]]:
    """Each cause the platform's rules declare, as the consequence's rule and the cause's."""

    return {(rule.name, each.cause) for rule in rules.RULES for each in rule.follows}


def _show(shown: dict[str, set[tuple[str, str]]], every: Iterable[Finding]) -> None:
    """Note in ``shown`` each declared cause ``every`` holds with its consequence, and each of the two without the other."""

    found = {finding_key(each): each for finding in every for each in finding.every}
    both = {
        (finding.rule, cause.rule): (finding, cause)
        for finding in found.values()
        for each in finding.follows
        if (cause := found.get(each.key)) is not None
    }
    raised = {finding.rule for finding in found.values()}
    shown["both"] |= both.keys()
    for consequence, cause in _declared() - both.keys():
        shown["cause"] |= {(consequence, cause)} if cause in raised else set()
        shown["consequence"] |= {(consequence, cause)} if consequence in raised else set()


def _section(finding: Finding) -> str:
    """Where Notifications keeps ``finding``: its rule's section, else the estate's."""

    declared = rule_for(finding.rule)
    return (declared.domain if declared else "") or INFRASTRUCTURE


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
    if presses := tuple(press.capability or press.label for press in finding.offered):
        parts.append(f"presses={presses!r}")
    if finding.notice:
        parts.append(f"notice={finding.notice.written!r}")
    return f"Raised({', '.join(parts)})," if len(parts) > 1 else f"{said},"
