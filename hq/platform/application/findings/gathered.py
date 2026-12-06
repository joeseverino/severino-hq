"""What the finding rules that read HQ's own records find (``FindingRule.gathered``).

They run as the estate is gathered, before derivation, so deriving reads
nothing of its own. A rule about a section's records reads them only for a
reader of what the section declares.
"""

from collections import defaultdict

from ..derivations import derivation
from ..derived_inputs import estate_variant
from ..integration_validation import required_capability_names
from ..integrations import held_graph
from ..security import Principal
from .model import Finding, FindingEstate, FindingRule, Gathered
lazy from ..domains import all_domains, composition, resources_of
lazy from .rules import finding_rules, ran


def gather_findings(estate: FindingEstate, *, principal: Principal, rule: str = "") -> Gathered:
    """What each rule that reads HQ's records finds, by rule; only ``rule``'s when one is asked."""

    extensions = {domain.id for domain in all_domains() if domain.origin == "extension"}
    found: dict[str, tuple[Finding, ...]] = {}
    theirs: defaultdict[str, list[str]] = defaultdict(list)
    for declared in finding_rules():
        if not declared.gathered or (rule and declared.name != rule) or not _reads_section(principal, declared):
            continue
        if declared.domain in extensions:
            theirs[declared.domain].append(declared.name)
        else:
            found[declared.name] = ran(declared, estate)
    for domain, names in theirs.items():
        found |= _extension_found(principal, domain, tuple(names), estate)
    return found


# An extension's rules read tables the host cannot name, so they are learned
# as they run, in a derivation apart from the estate's own: the estate's reads
# stay shared with the rest of the request. Its rules read their records and
# ``estate.principal``, never the topology, so the estate does not key it.
@derivation(
    "extension.findings",
    reads=(),
    vary=lambda principal, domain, names, _estate: (estate_variant(principal), domain, names, composition()),
    learns=True,
    ahead=0,
)
def _extension_found(
    principal: Principal, domain: str, names: tuple[str, ...], estate: FindingEstate
) -> dict[str, tuple[Finding, ...]]:
    return {declared.name: ran(declared, estate) for declared in finding_rules() if declared.name in names}


def _reads_section(principal: Principal, rule: FindingRule) -> bool:
    resources = held_graph().resources
    return principal.permits(
        *(gate for name in resources_of(rule.domain) for gate in required_capability_names(resources[name]))
    )
