"""Findings about reach: a connection that does not answer, and a certificate consumer HQ cannot get to."""

from hq.domains.control_plane.provider_adapters.contracts import ADDRESS_FAILURE

from ..entity_links import entity_link
from ..findings.model import (
    Finding,
    FindingEstate,
    FindingRule,
    fact_values,
    open_the_path,
    reconcile_remedy,
)
from ..findings.steps import Do, Yours
from ..labels import say
from ..moments import when
from ..tone import Tone
from ..ui import agreed, ended
from . import credential_findings
from .credential_findings import mint_steps
from .lifecycle import STATE_FACT, UNREADABLE, Lifecycle
lazy from ..topology_facts import PATH_DENIED, UNREACHABLE


def _connection_not_answering(estate: FindingEstate) -> tuple[Finding, ...]:
    """A connection whose last probe got no answer, or whose credential is refused."""

    found: list[Finding] = []
    for node in estate.nodes():
        # Said once for its controller, by connections-lost.
        if node.kind != "connection" or fact_values(node, credential_findings.UNREPORTED):
            continue
        states = set(fact_values(node, STATE_FACT))
        if not states & UNREADABLE:
            continue
        refusal = next((value for key, value in node.facts if key == "credential-refused"), None)
        refused = refusal is not None
        # Refused for a playbook's login, which its machine's finding says.
        if not refused and Lifecycle.UNREACHABLE not in states:
            continue
        # A controller's row says what its probe got; a connection no
        # controller reports carries its description there instead.
        error = refusal or (node.detail if node.controller_id else "")
        failure = credential_findings.failure_of_node(node)
        found.append(
            Finding(
                rule="connection-not-answering",
                subject=node.id,
                claim=(
                    "Credential refused"
                    if refused
                    else f"The address is not {_service(node)}'s API"
                    if failure == ADDRESS_FAILURE
                    else "Not answering"
                ),
                severity=Tone.ATTENTION,
                gist=ended(error)
                if error
                else say(t"Last checked {when(node.observed_at)}.")
                if node.observed_at
                else "",
                evidence=(
                    *((("Error", error),) if error else ()),
                    *((("Last checked", when(node.observed_at)),) if node.observed_at else ()),
                    *((("Cause", credential_findings.FAILURE_LABELS[failure]),) if failure and not refused else ()),
                ),
                fixes=mint_steps(node) if refused else credential_findings.answer_steps(node),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _service(node) -> str:
    """What a connection talks to, by the name its owner knows it by."""

    return node.subtitle or "the service"


def _unreachable_consumer(estate: FindingEstate) -> tuple[Finding, ...]:
    """A name this estate serves that the last reading could not reach.

    A claim about one path, from the machine that verifies to the machine that
    serves, never that the certificate is wrong: the other consumers were read
    and agree. Left unread, a consumer keeps whatever it was last given and
    nothing would notice it going stale, which this rule exists to make loud.
    """

    found: list[Finding] = []
    for held in estate.records():
        node = held.record
        # Every entry shares one key, so a dictionary of the node's facts would
        # report one unreachable name however many there were.
        names = fact_values(node, UNREACHABLE)
        if not names:
            continue
        # The tailnet refusing the path is a different claim from the consumer
        # being down, and only one of them has a fix worth offering. Present,
        # the policy was asked and said no; absent, it said yes or was never
        # swept, and neither is a reason to send anybody at an access policy.
        refused = fact_values(node, PATH_DENIED)
        found.append(
            Finding(
                rule="unreachable-consumer",
                **held.placed,
                claim=f"Could not check it on {names[0]}"
                if len(names) == 1
                else f"Could not check it in {len(names)} places",
                severity=Tone.SERIOUS,
                gist=agreed(
                    len(names),
                    *(
                        ("The tailnet policy blocks it.", "The tailnet policy blocks them.")
                        if refused
                        else ("It did not answer.", "They did not answer.")
                    ),
                ),
                evidence=(
                    *(("Did not answer", entity_link("service", name)) for name in names),
                    *(("Blocked by tailnet policy", path) for path in refused),
                ),
                fixes=open_the_path(node) if refused else reconcile_remedy(node),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "connection-not-answering",
        "Connection not answering",
        Tone.ATTENTION,
        _connection_not_answering,
        remedy=Yours(
            Do("Open the connection and fix what its error says.", label="Fix the connection's error"),
            "HQ cannot change 1Password or your network.",
        ),
        bars={Tone.ATTENTION: "a connection fails its check"},
    ),
    FindingRule(
        "unreachable-consumer",
        "Certificate not checked",
        Tone.SERIOUS,
        _unreachable_consumer,
        remedy=Yours(
            Do("Make it reachable from the controller's machine.", label="Make it reachable"),
            "HQ cannot reach it any other way.",
        ),
        # Says the same thing with the name of the consumer in it. The generic
        # rule would otherwise put this in front of an operator twice.
        subsumes=("reporting-a-fault",),
        bars={Tone.SERIOUS: "a place a certificate is installed does not answer"},
    ),
)
