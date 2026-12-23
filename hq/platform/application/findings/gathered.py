"""What the finding rules that read HQ's own records find (``FindingRule.gathered``).

They run as the estate is gathered, before derivation, so deriving reads
nothing of its own. A rule about a section's records reads them only for a
reader of what the section declares.
"""

from collections import defaultdict
from functools import cache, partial

from ..composed_providers import provided
from ..derived_inputs import estate_variant
from ..integration_validation import required_capability_names
from ..integrations import held_graph
from ..security import Principal
from .model import Finding, FindingEstate, FindingRule, Gathered
lazy from ..domains import all_domains, composition, resources_of
lazy from .rules import detected, finding_rules, ran, served


def gather_findings(estate: FindingEstate, *, principal: Principal, rule: str = "") -> Gathered:
    """What each rule that reads HQ's records finds, by rule; only ``rule``'s when one is asked."""

    sections = {domain.id for domain in all_domains() if domain.integration.findings is not None}
    found: dict[str, tuple[Finding, ...]] = {}
    theirs: defaultdict[str, dict[str, FindingRule]] = defaultdict(dict)
    reads = cache(partial(_reads_section, principal))
    for declared in finding_rules():
        if not declared.gathered or (rule and declared.name != rule) or not reads(declared.domain):
            continue
        if declared.domain in sections:
            theirs[declared.domain][declared.name] = declared
        else:
            found[declared.name] = ran(declared, estate)
    for domain, asked in theirs.items():
        section = provided(f"findings.{domain}", _section_found, keyed=_section_keyed)
        answered = section(principal, tuple(asked), estate)
        found |= {name: served(asked[name], each, estate) for name, each in answered.items()}
    return found


# A section's rules (a host section's or an extension's, through its
# integration's ``findings``) read its records and ``estate.principal``, never
# the topology, which ``served`` reads after: so each section's findings are
# an answer of their own, kept until a table its rules were seen to read is
# written, and a change to the estate composes them as they stand.
def _section_keyed(principal: Principal, names: tuple[str, ...], _estate: FindingEstate) -> tuple[object, ...]:
    return (estate_variant(principal), names, composition())


def _section_found(
    _principal: Principal, names: tuple[str, ...], estate: FindingEstate
) -> dict[str, tuple[Finding, ...]]:
    return {declared.name: detected(declared, estate) for declared in finding_rules() if declared.name in names}


def _reads_section(principal: Principal, domain: str) -> bool:
    resources = held_graph().resources
    return principal.permits(
        *(gate for name in resources_of(domain) for gate in required_capability_names(resources[name]))
    )
