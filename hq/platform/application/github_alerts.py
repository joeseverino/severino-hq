"""The open security alerts GitHub holds of a repository, counted for every page that says them."""

from collections import Counter
from collections.abc import Collection
from typing import TYPE_CHECKING, ClassVar

from django.utils.text import get_text_list

from .containers.image_findings import SERIOUS
from .labels import dotted
from .tone import Phrase, Tone
from .ui import counted

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.contract import ReadingPart
    from hq.domains.control_plane.observations.github import RepositoryRecord
    from hq.domains.control_plane.observations.github_pulls import AlertCounts

# The one severity secret scanning reports: a credential found in the code.
LEAKED = "leaked"
# Alert severities, worst first, across every part that reports them.
SEVERITY_ORDER = ("critical", "high", "medium", "moderate", "low", "note", "warning", "error", LEAKED, "unknown")
# The alerts that put a repository in Notifications: a leaked credential is
# usable by whoever reads the code, whatever its scanner calls it.
SERIOUS_ALERTS = (*SERIOUS, LEAKED)
# How GitHub marks an alert in a package only building or testing uses.
DEVELOPMENT = "development"


def severity_rank(level: str) -> int:
    return SEVERITY_ORDER.index(level) if level in SEVERITY_ORDER else len(SEVERITY_ORDER)


class OpenAlerts:
    """What a repository's open alerts come to, by its reading."""

    __slots__ = ()

    # Each part of the reading that holds alerts.
    alert_parts: ClassVar[Collection[ReadingPart]]
    record: RepositoryRecord
    unoffered: frozenset[str]

    def alerts_of(self, part: ReadingPart) -> AlertCounts:
        """``part``'s open alerts by severity, none where it was not read."""

        return next((counts for name, counts in self.record.alerts.items() if name == part.name), {})

    def alerts_at(self, level: str) -> int:
        return sum(counts.get(level, 0) for counts in self.record.alerts.values())

    @property
    def in_development(self) -> Counter[str]:
        """Open Dependabot alerts by severity, of packages only building or testing uses."""

        alerts = self.record.dependabot_alerts or ()
        return Counter(alert.get("severity", "") for alert in alerts if alert.get("scope") == DEVELOPMENT)

    def reaches(self, *levels: str) -> bool:
        """Whether an alert at one of ``levels`` is open in what runs, so
        not in a development dependency alone."""

        return any(self.alerts_at(level) > self.in_development[level] for level in levels)

    def development_said(self, of: AlertCounts, levels: Collection[str] = ()) -> str:
        """How many of the alerts ``of`` counts, at ``levels`` where some are
        named, are in a development dependency; "" for none."""

        held, every = (
            sum(n for level, n in counts.items() if not levels or level in levels)
            for counts in (self.in_development, of)
        )
        said = "in a development dependency" if held == 1 else "in development dependencies"
        return "" if not held else said if held == every else f"{held} {said}"

    @property
    def serious_alerts(self) -> int:
        return sum(self.alerts_at(level) for level in SERIOUS_ALERTS)

    @property
    def leaked_credentials(self) -> int:
        return self.alerts_at(LEAKED)

    @property
    def open_alerts(self) -> int:
        return sum(sum(counts.values()) for counts in self.record.alerts.values())

    @property
    def severities(self) -> list[str]:
        """Open alerts by severity in words, worst first: ``["2 high", "1 low"]``."""

        totals = self._totals
        return [f"{totals[level]} {level}" for level in sorted(totals, key=severity_rank)]

    @property
    def _totals(self) -> Counter[str]:
        totals: Counter[str] = Counter()
        for counts in self.record.alerts.values():
            totals.update(counts)
        return totals

    @property
    def serious_said(self) -> tuple[str, str]:
        """What its serious alerts are called, as one and as many: leaked
        credentials where every one is, else serious alerts."""

        if self.leaked_credentials == self.serious_alerts:
            return "leaked credential", "leaked credentials"
        return "serious alert", "serious alerts"

    @property
    def alerts_said(self) -> Phrase:
        """The open alerts counted in their tone, the serious ones named in the
        words Notifications counts them in, and none as clear only where
        every part was read. Every page that counts a repository's alerts says
        this."""

        if not self.record.alerts:
            return Phrase(
                "Not offered" if self.unoffered.issuperset(part.name for part in self.alert_parts) else "Not read"
            )
        if not self.open_alerts:
            read = [part.label for part in self.alert_parts if part.name in self.record.alerts]
            return Phrase(f"No open {get_text_list(read, 'or')}") if self.alerts_unread else Phrase("Clear", Tone.GOOD)
        if not self.serious_alerts:
            return Phrase(counted(self.open_alerts, "open alert", "open alerts"), Tone.ATTENTION)
        serious = counted(self.serious_alerts, *self.serious_said)
        tone = Tone.SERIOUS if self.reaches(*SERIOUS_ALERTS) else Tone.ATTENTION
        if self.serious_alerts == self.open_alerts:
            return Phrase(serious, tone)
        return Phrase(f"{counted(self.open_alerts, 'open alert', 'open alerts')}, {serious}", tone)

    @property
    def alerts_unread(self) -> str:
        """The parts whose alerts were not read while another's were, and those GitHub does not offer here."""

        if not self.record.alerts:
            return ""
        missing = [part for part in self.alert_parts if part.name not in self.record.alerts]
        unoffered = [part.label for part in missing if part.name in self.unoffered]
        unread = [part.label for part in missing if part.name not in self.unoffered]
        return str(
            dotted(
                f"Not read: {', '.join(unread)}" if unread else "",
                f"Not offered: {', '.join(unoffered)}" if unoffered else "",
            )
        )

    @property
    def alerts_detail(self) -> str:
        """What stands behind ``alerts_said``: the open alerts by severity,
        those in a development dependency, and the parts not read."""

        return str(dotted(*self.severities, self.development_said(self._totals), self.alerts_unread))
