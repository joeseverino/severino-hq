"""Every finding rule HQ knows: the closed list of rule modules, the one place a
rule runs, and where each rule is declared."""

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from django.conf import settings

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
from ..connections import credential_findings, findings as connection_findings
from ..containers import findings as container_findings
from ..display_words import refused
from ..records import findings as record_findings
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
lazy from ..estate import estate_reading
lazy from ..moments import when
lazy from ..routes import reverse
lazy from ..ui import counted, ended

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
    record_findings,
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
        Do("Read the check's error in Errors, then fix what raised it.", label="Read the check's error"),
        "HQ keeps what the check raised, not why.",
    ),
    bars={Tone.ATTENTION: "a check raised an error, so what it would find is not known"},
    clears="the check runs without an error",
    domain="hq.errors",
)


RULES: tuple[FindingRule, ...] = (*(rule for module in RULE_MODULES for rule in module.RULES), COULD_NOT_RUN)


_RULE_BY_NAME = {rule.name: rule for rule in RULES}
if len(_RULE_BY_NAME) != len(RULES):
    raise ValueError("Two finding modules use the same rule name.")


def finding_rules() -> tuple[FindingRule, ...]:
    """Every claim HQ knows how to make about itself."""

    return RULES


def ran(declared: FindingRule, estate: FindingEstate) -> tuple[Finding, ...]:
    """What ``declared`` finds in ``estate``: the one place a rule's detector
    runs, so a rule that raises costs only its own findings, said in their
    place as a finding of ``COULD_NOT_RUN``."""

    try:
        return declared.detect(estate)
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
        return (
            f"{counted(self.rules, 'check')} over {counted(self.machines, 'machine')} and "
            f"{counted(self.services, 'service')}, from readings {when(self.read_at)}."
        )


def coverage() -> Coverage:
    """The checks counted over the machines and services their pages list."""

    estate = estate_reading()
    return Coverage(len(RULES), len(estate.machines), len(estate.services), cadence.controller_standing().seen_at)


def rule_for(name: str) -> FindingRule | None:
    return _RULE_BY_NAME.get(name)


@cache
def rule_origin(name: str) -> dict[str, Any] | None:
    """Where a rule comes from, as a card's panel says it: its name, title and
    severity, what it stands in for, and the file and line its detector is
    declared at, relative to the checkout. Rules are fixed at import, so this
    is read once per process."""

    rule = rule_for(name)
    if rule is None:
        return None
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
