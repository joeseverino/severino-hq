"""Every finding rule HQ knows, as the Checks page lists them: by the section
each raises its findings under, with its bars and how many it has open."""

from collections import Counter
from dataclasses import dataclass
from operator import attrgetter

from django.utils.text import get_text_list

from ..attention import INFRASTRUCTURE, rated
from ..labels import capfirst
from ..routes import reverse
from ..security import Principal
from ..tables import Cell, DataTable, Field, Group, Row
from ..tone import Tone
from ..ui import ended
from ..url_query import with_query
from .derived import raised_findings
from .model import FindingRule
from .rules import finding_rules, stood_for
from .steps import Plays, Remedy, Runs
lazy from ..capabilities import capability_words
lazy from ..domains import host_domains
lazy from ..page_reads import here


@dataclass(frozen=True, slots=True)
class Check:
    """One rule, and how many findings it has open for the reader: those its count's link lists, so one
    beneath its cause is the cause's."""

    rule: FindingRule
    open: int


def _anchor(name: str) -> str:
    return f"check-{name}"


def check_url(name: str) -> str:
    """Where the check named ``name`` is read: its row on the Checks page."""

    return f"{reverse('control_plane:checks')}#{_anchor(name)}"


def _raised(rule: FindingRule) -> Cell:
    """The bar of each level it is raised at, a line each, led by the level's
    name where there are several, then what clears it where that is said."""

    said = rated if len(rule.levels) > 1 else attrgetter("bar")
    first, *rest = (capfirst(said(level)) for level in rule.levels)
    clears = (Cell(f"Clears once {rule.clears}", muted=True),) if rule.clears else ()
    return Cell(first, lines=(*map(Cell, rest), *clears))


def _stands_in_for(rule: FindingRule) -> str:
    """The checks whose findings stand beneath its own (``Follows``), by title:
    each this install has the tools for, "" for none."""

    titles = {each.name: f"“{each.title}”" for each in finding_rules() if here(each.tools)}
    others = [titles[name] for name in stood_for(rule.name) if name in titles]
    return f"Stands in for {get_text_list(others, 'and')}" if others else ""


def _to_resolve(remedy: Remedy) -> Cell:
    """What settles a rule's findings: the command HQ runs, by its words;
    else its step, with why it is a person's where it is."""

    if isinstance(remedy, Runs):
        return Cell(remedy.intent or capability_words(remedy.capability, remedy.variant))
    why = () if isinstance(remedy, Plays) else (Cell(f"By hand: {remedy.why}", muted=True),)
    return Cell(remedy.step.text, lines=why)


def _open(check: Check) -> Cell:
    if not check.open:
        return Cell(str(check.open), muted=True)
    return Cell(str(check.open), with_query(reverse("control_plane:findings"), {"rule": check.rule.name}))


COLUMNS = (
    Field(
        "Check",
        value=lambda check: Cell(
            check.rule.title,
            lines=(
                Cell(check.rule.name, readout=True, muted=True),
                *((Cell(others, shows="more"),) if (others := _stands_in_for(check.rule)) else ()),
            ),
        ),
    ),
    Field("Severity", kind="status", value=lambda check: Cell.state(check.rule.severity.urgency)),
    Field("Raised", drop=2, value=lambda check: _raised(check.rule)),
    Field(
        "To resolve",
        drop=1,
        value=lambda check: _to_resolve(check.rule.remedy),
    ),
    Field("Open", kind="numeric", css="key-col", value=_open),
)


def checks(principal: Principal) -> DataTable:
    """The table of every rule about this install, its own or of a tool it
    has, grouped by the section it raises under, in the order the rules are
    declared."""

    raised = Counter(finding.rule for finding in raised_findings(principal=principal))
    labels = {domain.id: domain.label for domain in host_domains()}
    grouped: dict[str, list[Row]] = {}
    for rule in finding_rules():
        if not (raised[rule.name] or here(rule.tools)):
            continue
        check = Check(rule, raised[rule.name])
        grouped.setdefault(rule.domain or INFRASTRUCTURE, []).append(
            Row(
                tuple(column.cell(check) for column in COLUMNS if column.value),
                id=_anchor(rule.name),
            )
        )
    return DataTable(
        "Checks",
        COLUMNS,
        groups=tuple(Group(labels.get(domain, domain), tuple(rows), counted=True) for domain, rows in grouped.items()),
    )


def tones() -> str:
    """The four severities, most severe first, and which reach Needs you."""

    every = get_text_list([tone.urgency for tone in Tone], "and")
    reach = get_text_list([tone.urgency for tone in Tone if tone.acted_on], "and")
    return f"Severities, most severe first: {ended(every)} {reach} reach Needs you."
