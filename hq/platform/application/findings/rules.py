"""Every finding rule HQ knows: the platform's closed list of rule modules and
each domain's own, the one place a rule runs, and where each rule is declared."""

import inspect
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

lazy from hq.platform.application.freshness import unswept

from .. import (
    automation_findings,
    automation_logins,
    automation_sources,
    certificate_expiry,
    certificate_renewal,
    deploy_flow,
    docker_estate,
    github_findings,
    inbound_findings,
    machine_findings,
    posture,
    release_findings,
    tailnet_device_findings,
    tailnet_findings,
    worker_findings,
)
from ..absence import NotRead
from ..action_links import read_link
from ..connections import credential_findings, findings as connection_findings
from ..containers import findings as container_findings
from ..display_words import refused
from ..labels import say
from ..tone import Tone
from . import (
    backup as backup_findings,
    contradiction as contradiction_findings,
    controller as controller_findings,
    dns as dns_findings,
    filesystem as filesystem_findings,
    health as health_findings,
    perimeter as perimeter_findings,
    proxy as proxy_findings,
    reboot as reboot_findings,
    reference as reference_findings,
    registration as registration_findings,
    render_status as render_status_findings,
    repository as repository_findings,
    unit as unit_findings,
    zone as zone_findings,
)
from .model import (
    Finding,
    FindingEstate,
    FindingRule,
    opens,
)
from .steps import Do, Yours
lazy from .. import cadence
lazy from ..domains import all_domains
lazy from ..estate import estate_reading
lazy from ..moments import when
lazy from ..plugins import composition
lazy from ..references import resolve_many
lazy from ..routes import reverse
lazy from ..security import cli_principal
lazy from ..ui import counted, ended

if TYPE_CHECKING:
    from ..plugins import Composition
    from ..security import Principal

# Every module that raises findings declares its rules beside its detectors.
# This is the closed set, in the order pages list the rules.
RULE_MODULES = (
    docker_estate,
    container_findings,
    perimeter_findings,
    connection_findings,
    credential_findings,
    github_findings,
    render_status_findings,
    unit_findings,
    filesystem_findings,
    reboot_findings,
    health_findings,
    certificate_expiry,
    certificate_renewal,
    registration_findings,
    zone_findings,
    reference_findings,
    controller_findings,
    tailnet_findings,
    tailnet_device_findings,
    dns_findings,
    contradiction_findings,
    proxy_findings,
    posture,
    automation_findings,
    automation_logins,
    automation_sources,
    backup_findings,
    inbound_findings,
    deploy_flow,
    release_findings,
    machine_findings,
    repository_findings,
    worker_findings,
)


def _of_checks_that_raised(_estate: FindingEstate) -> tuple[Finding, ...]:
    """Nothing read from the estate: ``ran`` raises each of its findings, in place of a check that raised."""

    return ()


COULD_NOT_RUN = FindingRule(
    "check-could-not-run",
    "Checks that could not run",
    Tone.ATTENTION,
    _of_checks_that_raised,
    remedy=Yours(
        Do("Read the check's error in Errors, then fix its cause.", label="Read error"),
        "HQ records the error, not its cause.",
    ),
    bars={Tone.ATTENTION: "a check failed with an error, so what it would find is unknown"},
    clears="the check runs without an error",
    domain="hq.errors",
)


RULES: tuple[FindingRule, ...] = (*(rule for module in RULE_MODULES for rule in module.RULES), COULD_NOT_RUN)


@dataclass(frozen=True, slots=True)
class _Composed:
    """Every rule of one composition, and each by its name."""

    of: Composition
    rules: tuple[FindingRule, ...]
    by_name: dict[str, FindingRule]
    # Each rule's ``rule_origin``, read once its panel first asks.
    origins: dict[str, dict[str, Any]] = field(default_factory=dict)


_COMPOSED: list[_Composed] = []


def finding_rules() -> tuple[FindingRule, ...]:
    """Every claim HQ knows how to make: the platform's, then each domain's
    (``PluginIntegration.findings``), a host section's or an extension's,
    raised under that domain."""

    return _composed().rules


def _composed() -> _Composed:
    now = composition()
    if _COMPOSED and _COMPOSED[0].of is now:
        return _COMPOSED[0]
    declared = (
        *RULES,
        *(
            _raised_under(domain.id, rule)
            for domain in all_domains()
            if domain.integration.findings is not None
            for rule in domain.integration.findings()
        ),
    )
    by_name = {rule.name: rule for rule in declared}
    if len(by_name) != len(declared):
        shared = sorted(name for name, count in Counter(rule.name for rule in declared).items() if count > 1)
        raise ImproperlyConfigured(f"Two finding rules use the name {', '.join(shared)}.")
    _COMPOSED[:] = [_Composed(now, declared, by_name)]
    return _COMPOSED[0]


def _raised_under(domain: str, rule: FindingRule) -> FindingRule:
    """``rule`` as its domain declares it: raised under that domain, which
    gates who is told its findings, and run as HQ's records are read."""

    if rule.domain not in ("", domain):
        raise ImproperlyConfigured(f"{domain}'s finding rule {rule.name!r} names another section, {rule.domain}.")
    return replace(rule, domain=domain, gathered=True)


def ran(declared: FindingRule, estate: FindingEstate) -> tuple[Finding, ...]:
    """What ``declared`` finds in ``estate``."""

    return served(declared, detected(declared, estate), estate)


def served(declared: FindingRule, found: tuple[Finding, ...], estate: FindingEstate) -> tuple[Finding, ...]:
    """``found``, a finding about a name that serves nothing left out unless
    ``declared`` stands on one (``FindingRule.unserved_names``): the one read
    of the topology a section's rule needs, made outside what it detects."""

    if declared.unserved_names:
        return found
    return tuple(finding for finding in found if estate.serves(finding.subject))


def detected(declared: FindingRule, estate: FindingEstate) -> tuple[Finding, ...]:
    """What ``declared``'s detector finds, placed for its reader: the one
    place a rule's detector runs, so a rule that raises costs only its own
    findings, said in their place as a finding of ``COULD_NOT_RUN``."""

    try:
        # An extension's detector is typed by nothing HQ checks.
        answered: tuple[object, ...] = tuple(declared.detect(estate))
        found = tuple(item for item in answered if isinstance(item, Finding))
        if len(found) != len(answered):
            stray = next(item for item in answered if not isinstance(item, Finding))
            raise TypeError(f"The finding rule {declared.name} answered {stray!r}, which is not a Finding.")
        return _placed(found, estate.principal or cli_principal())
    except Exception as error:  # noqa: BLE001 - one check that raises never takes every other's findings with it
        refused(f"The finding rule {declared.name} raised.", f"The finding rule {declared.name} could not run.", error)
        return (
            Finding(
                rule=COULD_NOT_RUN.name,
                subject="",
                part=declared.name,
                claim=f"{declared.title} not checked",
                severity=COULD_NOT_RUN.severity,
                gist=ended(f"It raised {type(error).__name__}"),
                evidence=(("Error", type(error).__name__),),
                primary=opens("Open errors", reverse("errors:list")),
            ),
        )


def _placed(found: tuple[Finding, ...], principal: Principal) -> tuple[Finding, ...]:
    """``found``, each finding about a record linked to that record's page as
    ``principal`` is shown it, and one about a record of a kind not named to
    them left out, so a finding never tells of a record its reader may not see."""

    if not any(finding.about is not None for finding in found):
        return found
    links = iter(resolve_many([(str(f.about), "") for f in found if f.about is not None], principal=principal))
    placed = []
    for finding in found:
        link = next(links) if finding.about is not None else None
        if finding.about is not None and link is None:
            continue
        if link is not None and link.url and finding.subject_link is None:
            finding = replace(finding, subject_link=read_link("subject", link.label, link.url))
        placed.append(finding)
    return tuple(placed)


@dataclass(frozen=True, slots=True)
class Coverage:
    """What an empty findings page was checked over, so "no problems" says how far it goes."""

    rules: int
    machines: int
    services: int
    # When the controller last reported; None when it never has.
    read_at: datetime | None

    @property
    def absent(self) -> NotRead | None:
        """Why nothing was checked, where the controller never reported."""

        return unswept() if self.read_at is None else None

    @property
    def sentence(self) -> str:
        return say(
            t"{counted(self.rules, 'check')} over {counted(self.machines, 'machine')} and "
            t"{counted(self.services, 'service')}, from readings {when(self.read_at)}."
        )


def coverage() -> Coverage:
    """The checks counted over the machines and services their pages list."""

    estate = estate_reading()
    return Coverage(
        len(finding_rules()), len(estate.machines), len(estate.services), cadence.controller_standing().seen_at
    )


def rule_for(name: str) -> FindingRule | None:
    return _composed().by_name.get(name)


def rule_origin(name: str) -> dict[str, Any] | None:
    """Where a rule comes from, as a card's panel says it: its name, title and
    severity, what it stands in for, and the file and line its detector is
    declared at, relative to the checkout."""

    composed = _composed()
    if (rule := composed.by_name.get(name)) is None:
        return None
    if name not in composed.origins:
        composed.origins[name] = _origin(rule)
    return composed.origins[name]


def _origin(rule: FindingRule) -> dict[str, Any]:
    where = ""
    try:
        source, line = _declared_at(rule.detect)
        where = f"{source.relative_to(settings.BASE_DIR)}:{line}"
    except OSError, StopIteration, TypeError, ValueError:
        where = ""
    return {
        "rule": rule.name,
        "title": rule.title,
        "severity": rule.severity,
        "subsumes": list(rule.subsumes),
        "where": where,
    }


def _declared_at(detect: Callable[..., Any]) -> tuple[Path, int]:
    """A detector's file and line: a function's own, or for a declaration such
    as an ``OnEachMachine``, which ``inspect`` cannot place, the line binding
    it in the rule module that holds it."""

    if inspect.isfunction(detect):
        return Path(inspect.getsourcefile(detect) or ""), inspect.getsourcelines(detect)[1]
    module = next(module for module in RULE_MODULES if any(rule.detect is detect for rule in module.RULES))
    name = next(name for name, value in vars(module).items() if value is detect)
    lines, _start = inspect.getsourcelines(module)
    return Path(inspect.getsourcefile(module) or ""), next(
        number for number, text in enumerate(lines, 1) if text.startswith(f"{name} =")
    )
