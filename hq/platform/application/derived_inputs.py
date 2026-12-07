"""What the estate's derived facts read, declared once.

Every model a derivation queries is named here, so the topology, the findings
and the action queue agree on what a change to the estate is. A host table a
derivation reads without declaring fails ``test_derivations``. An installed
extension's tables cannot be named here: a derivation learns those the first
time it reads them and keys its answers on them from then on (``derivations``).
"""

from functools import cache
from typing import Any

lazy from .cadence import recently_used
lazy from .demo import showing_demo
lazy from .domains import composition
lazy from .hq_self import scoped_served_at, scoped_served_port

# The estate: what is declared, what the controller observed, and the readings
# and registry records joined to them.
ESTATE_READS: tuple[str, ...] = (
    "control_plane.ManagedResource",
    "control_plane.ProviderInventory",
    "control_plane.ProviderConnection",
    "control_plane.NotManaged",
    "control_plane.OperationRequest",
    "control_plane.ApprovalRequest",
    "control_plane.ReadRequest",
    "control_plane.CertificateMaterial",
    "control_plane.CapabilityRule",
    "control_plane.RefusedReport",
    # What the providers' events told since each reading, laid over it.
    "control_plane.InboundFact",
    # The adopted playbooks, which offer themselves as a finding's remedy.
    "control_plane.AdoptedCatalog",
    "core.UpstreamReading",
    "projects.Project",
    "analytics.AnalyticsSite",
    "analytics.RumDaily",
)

# The findings: the estate, and each record section a finding rule reads
# (``records.findings``).
FINDINGS_READS: tuple[str, ...] = (
    *ESTATE_READS,
    # The latest scan says which machines a playbook investigation can reach.
    "control_plane.SourceProposal",
    "assets.Asset",
    "calendars.Entry",
    "content.ContentItem",
    "content.ContentItem_related_documentation",
    "docs_index.DocumentationRecord",
    "expenses.Expense",
    "receipts.Receipt",
)

# The composed queue: the findings, and the held requests, each said with
# its asker's account name (``history.asked_by``).
QUEUE_READS: tuple[str, ...] = (*FINDINGS_READS, "auth.User")

# The queue as one reader reads it (``attention.readable_by``): the composed
# queue, whether each held request's asker is paused or blocked, which
# decides whether it is offered for approval (``approvals.refusals``), and
# the person a credential signs in as (``security.person_of``).
READER_QUEUE_READS: tuple[str, ...] = (
    *QUEUE_READS,
    "core.AgentAccess",
    "core.AgentIdentity",
    "core.AgentDevice",
    "core.LinkedAccount",
)


# The dashboard's cards and overviews: the queue, whose items about HQ its own
# service carries in its health, and each record domain's headline reading,
# which the findings read already.
DASHBOARD_READS: tuple[str, ...] = QUEUE_READS


def composed_variant() -> tuple[Any, ...]:
    """What a composition of every domain depends on besides rows and the clock.

    What the estate does, whether the reader asked for a demo, which an
    extension's part is worded by, and which providers compose it.
    """

    return (*estate_variant(), showing_demo(), composition())


def estate_variant(principal: Any = None) -> tuple[Any, ...]:
    """What an estate derivation depends on besides rows and the clock.

    Who is reading, since a projection is narrowed to what they may see; the
    address and port the request reached HQ on, which place HQ's own service;
    and whether HQ is in use, which sets the sweep interval a finding quotes.
    """

    reader: tuple[Any, ...] = ()
    if principal is not None:
        reader = (
            principal.actor,
            principal.interface,
            tuple(sorted(str(item) for item in principal.capabilities)),
        )
    return (*reader, tuple(scoped_served_at()), scoped_served_port(), recently_used())


# A part of a page names the read set it is drawn from, and the live stream
# (``core.live``) asks for it again when one of the set's tables changes.
def _reads() -> dict[str, tuple[str, ...]]:
    return {
        "estate": ESTATE_READS,
        "queue": READER_QUEUE_READS,
        "dashboard": (*DASHBOARD_READS, "control_plane.DashboardRefreshRequest"),
        "run": (
            "jobs.Job",
            "control_plane.OperationRequest",
            "control_plane.OperationHost",
            "control_plane.InboundFact",
        ),
    }


@cache
def reads() -> dict[str, tuple[str, ...]]:
    """What each part of a page can be drawn from, by the name it declares: model labels."""

    return _reads()


def region(name: str, drawn: bool = True) -> dict[str, str]:
    """The ``data-`` hooks of a part of a page drawn from the read set
    ``name`` while ``drawn``: a region of its page, asked for again when a
    change to it commits; none once the server stops drawing them."""

    if name not in reads():
        raise ValueError(f"{name!r} is no read set: {', '.join(reads())}.")
    return {"fragment": "", "fragment-live": name} if drawn else {}
