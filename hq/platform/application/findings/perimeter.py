"""Findings about a machine's edge: ports open to the internet, a perimeter nobody checked, a firewall that is not running, and reach nobody measured."""

from ..labels import capfirst
from ..reading_facts import OnEachConnection
from ..tone import Tone
from ..ui import agreed, ended
from .model import NAME_KINDS, Finding, FindingEstate, FindingRule, Level
from .steps import Do, Plays, Yours


def _reached_but_unmeasured(estate: FindingEstate) -> tuple[Finding, ...]:
    """A name a connection reports reaching that nothing is measuring.

    Infrastructure knows a connection reaches the name and analytics knows what
    each name it watches served; only the two together find the gap. An
    unmeasured site is a fact about HQ, where a measured one with no visitors is
    a fact about the site.
    """

    # Only names (a target alone is no site HQ knows) a connection reaches,
    # and only beside a measured sibling:
    # most of what HQ reaches never carries a web beacon, but four measured
    # names and a fifth without one is a gap someone can close.
    measured_peers: dict[str, bool] = {}
    reached_by: dict[str, str] = {}
    for edge in estate.topology.edges:
        if edge.kind != "reaches":
            continue
        reached_by.setdefault(edge.target, edge.source)
    by_id = {node.id: node for node in estate.nodes()}
    for target_id, connection_id in reached_by.items():
        node = by_id.get(target_id)
        if node is not None and node.pageviews is not None:
            measured_peers[connection_id] = True

    return tuple(
        Finding(
            subject=node.id,
            evidence=(
                (
                    "Read through",
                    (reader.label if (reader := by_id.get(reached_by[node.id])) else "a connection"),
                ),
                ("Visitor counts", "None"),
            ),
        )
        for node in estate.nodes()
        if node.kind in NAME_KINDS
        and node.pageviews is None
        and node.id in reached_by
        and measured_peers.get(reached_by[node.id])
    )


# A port that was dialed from outside and answered, which nothing means to
# publish: the invariant already broken, never a prediction that it might be.
_PERIMETER_OPEN = OnEachConnection(
    "answers-publicly",
    "Open port",
    claim=lambda ports: f"Open to the internet on {agreed(len(ports), 'port')} {', '.join(ports)}",
)


def _sentence(said: tuple[str, ...]) -> str:
    return ended(capfirst(" and ".join(said)))


# A perimeter reading that tried nothing proves nothing either way. Why, as
# ``topology_facts.perimeter_unchecked`` words it, in a sentence.
_PERIMETER_UNCHECKED = OnEachConnection(
    "perimeter-unchecked",
    "Not tested",
    gist=_sentence,
    words={
        "no public address": "the machine reported no public address",
        "no port to try": "the machine reported no port to try",
    },
)

# Enabled and dead is the state with no symptom: the rules are on disk, the
# unit is listed, and nothing is filtering. systemd's word for a unit that is
# not active, as a person says it.
_FIREWALL_STOPPED = OnEachConnection(
    "firewall-unit",
    "Firewall",
    gist=_sentence,
    words={
        "inactive": "Stopped",
        "failed": "Failed",
        "activating": "Starting",
        "deactivating": "Stopping",
    },
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "perimeter-open",
        "Ports open to the internet",
        (Level(Tone.SERIOUS, "a port answers from the internet"),),
        _PERIMETER_OPEN,
        remedy=Yours(
            Do("Close them in the machine's firewall.", label="Close ports"),
            "HQ cannot change the firewall.",
        ),
    ),
    FindingRule(
        "perimeter-unchecked",
        "Open ports not tested",
        (Level(Tone.ATTENTION, "HQ cannot test a machine for ports open to the internet"),),
        _PERIMETER_UNCHECKED,
        claim="Not tested for open ports",
        remedy=Yours(
            Do("Have the machine report its public addresses and ports.", label="Report addresses"),
            "HQ cannot change what the machine reports.",
        ),
    ),
    FindingRule(
        "firewall-stopped",
        "Firewall not running",
        (Level(Tone.SERIOUS, "a machine's firewall is not running, so its rules block nothing"),),
        _FIREWALL_STOPPED,
        claim="Its firewall is not running",
        remedy=Plays(Do("Start the firewall, then check it stays running.", label="Start firewall")),
    ),
    FindingRule(
        "reached-but-unmeasured",
        "No visitor counts",
        (Level(Tone.ATTENTION, "a name visitors reach has no visitor counts"),),
        _reached_but_unmeasured,
        remedy=Yours(Do("Turn on analytics for the name.", label="Turn on analytics"), "HQ cannot turn analytics on."),
    ),
)
