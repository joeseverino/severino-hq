"""Every finding rule HQ knows, as the Finding rules page lists them: by the section
each raises its findings under, with its bars and how many it has open."""

from collections import Counter
from dataclasses import dataclass
from operator import attrgetter

from django.utils.text import get_text_list

from ..labels import capfirst
from ..notification_sources import INFRASTRUCTURE, rated
from ..routes import reverse
from ..security import Principal
from ..tables import Cell, DataTable, Field, Group, Row
from ..url_query import with_query
from .derived import raised_findings
from .model import FindingRule
from .rules import finding_rules, stood_for
from .steps import Remedy, Runs
lazy from ..capabilities import capability_words
lazy from ..domains import host_domains
lazy from ..page_reads import here


@dataclass(frozen=True, slots=True)
class ListedRule:
    """One rule, and how many findings it has open for the reader: those its count's link lists, so one
    beneath its cause is the cause's."""

    rule: FindingRule
    open: int


def _anchor(name: str) -> str:
    return f"rule-{name}"


def rule_url(name: str) -> str:
    """Where the rule named ``name`` is read: its row on the Finding rules page."""

    return f"{reverse('control_plane:finding-rules')}#{_anchor(name)}"


def _raised(rule: FindingRule) -> Cell:
    """The bar of each level it is raised at, a line each, led by the level's
    name where there are several."""

    said = rated if len(rule.levels) > 1 else attrgetter("bar")
    first, *rest = (capfirst(said(level)) for level in rule.levels)
    return Cell(first, lines=tuple(map(Cell, rest)))


def _stands_in_for(rule: FindingRule) -> str:
    """The rules whose findings stand beneath its own (``Follows``), by title:
    each this install has the tools for, "" for none."""

    titles = {each.name: f"“{each.title}”" for each in finding_rules() if here(each.tools)}
    others = [titles[name] for name in stood_for(rule.name) if name in titles]
    return f"Replaces {get_text_list(others, 'and')}" if others else ""


def _to_resolve(remedy: Remedy) -> Cell:
    """What settles a rule's findings: the command HQ runs, by its words; else its step."""

    if isinstance(remedy, Runs):
        return Cell(remedy.intent or capability_words(remedy.capability, remedy.variant))
    return Cell(remedy.step.text)


def _open(listed: ListedRule) -> Cell:
    if not listed.open:
        return Cell(str(listed.open), muted=True)
    return Cell(str(listed.open), with_query(reverse("control_plane:findings"), {"rule": listed.rule.name}))


COLUMNS = (
    Field(
        "Rule",
        value=lambda listed: Cell(
            listed.rule.title,
            lines=(
                Cell(listed.rule.name, readout=True, muted=True),
                *((Cell(others, shows="more"),) if (others := _stands_in_for(listed.rule)) else ()),
            ),
        ),
    ),
    Field("Severity", kind="status", value=lambda listed: Cell.state(listed.rule.severity.urgency)),
    Field("When", drop=2, value=lambda listed: _raised(listed.rule)),
    Field(
        "Fix",
        drop=1,
        value=lambda listed: _to_resolve(listed.rule.remedy),
    ),
    Field("Open", kind="numeric", css="key-col", value=_open),
)


def rule_table(principal: Principal) -> DataTable:
    """The table of every rule about this install, its own or of a tool it
    has, grouped by the section it raises under, in the order the rules are
    declared."""

    raised = Counter(finding.rule for finding in raised_findings(principal=principal))
    labels = {domain.id: domain.label for domain in host_domains()}
    grouped: dict[str, list[Row]] = {}
    for rule in finding_rules():
        if not (raised[rule.name] or here(rule.tools)):
            continue
        listed = ListedRule(rule, raised[rule.name])
        grouped.setdefault(rule.domain or INFRASTRUCTURE, []).append(
            Row(
                tuple(column.cell(listed) for column in COLUMNS if column.value),
                id=_anchor(rule.name),
            )
        )
    return DataTable(
        "Finding rules",
        COLUMNS,
        groups=tuple(Group(labels.get(domain, domain), tuple(rows), counted=True) for domain, rows in grouped.items()),
    )
