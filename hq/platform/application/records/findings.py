"""The finding rule of a record section's backlog: what it holds that waits on a person.

A backlog is one finding that counts its records (drafts not published,
expenses with no receipt), raised under the section whose descriptor names
the rule (``PluginIntegration.findings``) and told only to a reader of what
that section declares. A record whose reference names nothing is one finding
of its own (``references.links_to_nothing``).
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date

from hq.platform.application.routes import reverse
from hq.platform.application.url_query import with_query

from ..entity_links import EntityLink
from ..findings.model import Finding, FindingEstate, FindingRule, Notice, opens
from ..findings.steps import Remedy
from ..labels import say
from ..quoted import Quoted
from ..tone import Tone
from ..ui import counted

# How many of a backlog's things a finding says by name before it counts the rest.
MOST_NAMED = 3


@dataclass(frozen=True, slots=True)
class Backlog:
    """What a section's backlog counts, and how its one finding says it.

    The title is the count and what is true of them, said whole for ``one``
    and for ``many``. ``named`` reads the records themselves, which then are
    the count: the first few are said by name, each a link to its own page
    with its ``detail`` beside it, and the rest are a count."""

    one: str
    many: str
    counts: str
    opens_as: str
    route: str
    query: Mapping[str, str]
    count: Callable[[], int] | None = None
    named: Callable[[], tuple[EntityLink, ...]] | None = None
    # Work in hand rather than a problem to fix: the occurrence its notice
    # tells of, read when it is raised.
    occurrence: Callable[[], date | str] | None = None

    def found(self, rule: str) -> tuple[Finding, ...]:
        named = self.named() if self.named is not None else ()
        count = len(named) if self.named is not None else self.count() if self.count is not None else 0
        if not count:
            return ()
        first = named[:MOST_NAMED]
        more = count - len(first)
        names = Quoted(", ".join(f"{link.label} ({link.detail})" if link.detail else link.label for link in first))
        return (
            Finding(
                rule=rule,
                subject="",
                claim=counted(count, self.one, self.many),
                severity=Tone.ATTENTION,
                gist=say(t"{names}{t' and {counted(more, "other")}' if more > 0 else ''}.") if names else "",
                evidence=((self.counts, f"{count:,}"),),
                primary=opens(self.opens_as, with_query(reverse(self.route), self.query)),
                offers=tuple(opens(link.label, link.url) for link in first if link.url),
                count=count,
                notice=Notice(self.occurrence()) if self.occurrence is not None else None,
            ),
        )


def backlog(rule: str, title: str, held: Backlog, *, remedy: Remedy, bar: str) -> FindingRule:
    """The rule of a section's backlog: one finding when the section holds records to work on, none when it holds none."""

    def detect(_estate: FindingEstate) -> tuple[Finding, ...]:
        return held.found(rule)

    return FindingRule(rule, title, Tone.ATTENTION, detect, remedy=remedy, bars={Tone.ATTENTION: bar})


def named(records) -> tuple[EntityLink, ...]:
    """Each record by the name it goes by, linked to its own page."""

    return tuple(
        EntityLink(Quoted(getattr(record, "label", None) or str(record)), record.get_absolute_url())
        for record in records
    )
