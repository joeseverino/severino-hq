"""Findings about reach: a connection that does not answer, and a certificate consumer HQ cannot get to."""

from django.utils.text import get_text_list

from hq.domains.control_plane.provider_adapters.contracts import ADDRESS_FAILURE

from ..action_links import READ_NOW_CAPABILITY, Press
from ..automation_logins import RULE as LOGIN_REFUSED, refused_there
from ..certificates import served, served_right
from ..entity_links import entity_link
from ..findings.controller import LOST, lost_with
from ..findings.model import (
    Finding,
    FindingEstate,
    FindingRule,
    Follows,
    Level,
    fact_values,
    open_the_path,
    reconcile_remedy,
)
from ..findings.steps import Do, Yours
from ..freshness import LAST_READ
from ..infrastructure import enabled_resources
from ..labels import capfirst, say
from ..moments import when
from ..tone import Tone
from ..topology_model import TopologyNode
from ..ui import agreed, ended
from . import credential_findings
from .credential_sight import Sight, lapsed, sight_by_connection
from .lifecycle import STATE_FACT, Lifecycle
lazy from ..topology_facts import PATH_DENIED

# The states in which nothing reads through a connection.
_SHUT = (Lifecycle.UNREPORTED, Lifecycle.REVOKED, Lifecycle.UNREACHABLE)


def _connection_not_answering(estate: FindingEstate) -> tuple[Finding, ...]:
    """A connection whose last probe got no answer, whose credential is
    refused, that its controller no longer reports, or that answers while a
    reading through it has failed for longer than HQ judges by the last one."""

    found: list[Finding] = []
    for node in estate.nodes():
        states = fact_values(node, STATE_FACT) if node.kind == "connection" else ()
        if (state := next((each for each in _SHUT if each in states), None)) is None:
            # A kind HQ declares records of is ``kind-never-swept``'s to say.
            seen = lapsed(sight_by_connection().get(node.connection_ref)) if states else ()
            if failed := tuple(each for each in seen if each.kind not in estate.declared_kinds):
                found.append(_reading_lapsed(node, failed))
            continue
        refusal = next(iter(fact_values(node, "credential-refused")), "")
        refused = state is Lifecycle.REVOKED
        # A controller's row says what its probe got; a connection no
        # controller reports carries its description there instead.
        error = refusal or (node.detail if node.controller_id else "")
        failure = credential_findings.failure_of_node(node)
        found.append(
            Finding(
                subject=node.id,
                claim=(
                    f"The address is not {credential_findings.service_of(node)}'s API"
                    if failure == ADDRESS_FAILURE and state is Lifecycle.UNREACHABLE
                    else str(state.label)
                ),
                gist=ended(error)
                if error
                else say(t"Last checked {when(node.observed_at)}.")
                if node.observed_at
                else "",
                evidence=(
                    *((("Error", error),) if error else ()),
                    *(("Said", words) for words in fact_values(node, "credential-refused-said") if words),
                    *((("Last checked", when(node.observed_at)),) if node.observed_at else ()),
                    *((("Cause", credential_findings.FAILURE_LABELS[failure]),) if failure and not refused else ()),
                ),
                steps=credential_findings.mint_steps(node) if refused else credential_findings.answer_steps(node),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def _reading_lapsed(node: TopologyNode, failed: tuple[Sight, ...]) -> Finding:
    return Finding(
        subject=node.id,
        claim=str(Lifecycle.READ_FAILED.label),
        gist=ended(failed[0].failure if len(failed) == 1 else get_text_list([each.label for each in failed], "and")),
        evidence=tuple(
            line
            for each in failed
            for line in (
                (each.label, each.error),
                *(((LAST_READ, when(each.observed_at)),) if each.observed_at else ()),
            )
        ),
        steps=(Press(READ_NOW_CAPABILITY),),
    )


_UNSEEN = Level(
    Tone.SERIOUS, "a place a certificate is installed does not answer, so HQ cannot see which one it serves"
)
_STILL_SERVED = Level(Tone.ATTENTION, "HQ cannot check a certificate on a server whose sites all serve the right one")


def _unreachable_consumer(estate: FindingEstate) -> tuple[Finding, ...]:
    """A name this estate serves that the last reading could not reach.

    A claim about one path, from the machine that verifies to the machine that
    serves, never that the certificate is wrong: the other consumers were read
    and agree. Left unread, a consumer keeps whatever it was last given and
    nothing would notice it going stale, which this rule exists to make loud.
    """

    found: list[Finding] = []
    records = estate.by_key()
    for resource in enabled_resources():
        certificate = served(resource)
        missed = certificate.unreachable_consumers if certificate else []
        if certificate is None or not missed or (held := records.get(resource.key)) is None:
            continue
        node = held.record
        # A server that could not be asked stands for every name it serves.
        servers = {each.consumer: each.reason for each in missed if not each.domain}
        names = [each.domain for each in missed if each.domain]
        apart = [each.domain for each in missed if each.domain and each.consumer not in servers]
        reasons = tuple(dict.fromkeys(filter(None, servers.values())))
        # The tailnet refusing the path is a different claim from the consumer
        # being down, and only one of them has a fix worth offering. Present,
        # the policy was asked and said no; absent, it said yes or was never
        # swept, and neither is a reason to send anybody at an access policy.
        refused = fact_values(node, PATH_DENIED)
        found.append(
            Finding(
                **held.placed,
                claim=f"Could not check it on {get_text_list([*servers] or apart, 'and')}"
                if servers or len(apart) == 1
                else f"Could not check it in {len(apart)} places",
                crossed=_STILL_SERVED if served_right(certificate) else _UNSEEN,
                gist=" ".join(ended(capfirst(each)) for each in reasons)
                if reasons and not refused
                else agreed(
                    len(servers or apart),
                    *(
                        ("The tailnet policy blocks it.", "The tailnet policy blocks them.")
                        if refused
                        else ("It did not answer.", "They did not answer.")
                    ),
                ),
                evidence=(
                    *(servers.items() if len(reasons) > 1 else ()),
                    *(("Did not answer", entity_link("service", name)) for name in names),
                    *(("Blocked by tailnet policy", path) for path in refused),
                ),
                steps=open_the_path(node) if refused else reconcile_remedy(node),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "connection-not-answering",
        "Connection not answering",
        (
            Level(
                Tone.ATTENTION,
                "a connection fails its check, or a reading through it fails until the last one is out of date",
            ),
        ),
        _connection_not_answering,
        gathered=True,
        remedy=Yours(
            Do("Open the connection and fix what its error says.", label="Fix connection"),
            "HQ cannot change its credential store or your network.",
        ),
        follows=(Follows(LOST, lost_with, quiet=True), Follows(LOGIN_REFUSED, refused_there, quiet=True)),
    ),
    FindingRule(
        "unreachable-consumer",
        "Certificate not checked",
        (_UNSEEN, _STILL_SERVED),
        _unreachable_consumer,
        remedy=Yours(
            Do("Settle what stops its server, then apply HQ's config again.", label="Fix server"),
            "HQ places and checks it only through its server.",
        ),
    ),
)
