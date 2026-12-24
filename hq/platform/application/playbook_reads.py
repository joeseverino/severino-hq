"""The adopted playbooks and their repository's scans as readable resources,
for an agent to find what to run, where, and what waits.

Each is read from what its page reads, so a read says what the pages say, plus
the machines a playbook can run on now (``playbook_reach.reachable``).
"""

from typing import Annotated, TypedDict

from . import automation_adoption, automation_runs, playbook_about
from .answers.page import ResourceCollection
from .automation_manifest import OperationManifest, PlaybookEffect
from .automation_sources import PLAYBOOKS as PAGE, Reviewed, standing
from .describe import Describe
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .labels import Listed
from .playbook_reach import reachable
from .projection import iso, page_of
from .record_errors import RecordNotFound
from .records.fields import RecordId
from .resources import EmptyQuery
from .security import Capability, Principal
from .tables import Fact

PLAYBOOKS = "playbooks"
SCANS = "playbook_scans"


class PlaybookRow(TypedDict):
    playbook: Annotated[str, Describe("The playbook's id, the key to read one by.")]
    title: Annotated[str, Describe("Its name in HQ, as its Run page is headed.")]
    capability: Annotated[
        str,
        Describe(
            "The command that runs it, by name, which `work` lists its runs by as `kind`. Its schema says what it "
            "takes, and its notes what it does."
        ),
    ]
    effect: Annotated[
        PlaybookEffect,
        Describe("What it does to a machine. Anything but a read waits for an operator's approval when an agent asks."),
    ]
    readings: Annotated[
        list[str],
        Describe(
            "The kinds of reading a run of it states, such as `apps.pull`. Once it ends, `runs` has each in the "
            "run's `stated`, by machine. Empty when it states its result alone."
        ),
    ]
    reachable: Annotated[
        list[str],
        Describe(
            "The machines a run of it may name now, each by its name in HQ. HQ's runner has a login to each "
            "as it needs. Each scan reads them anew."
        ),
    ]


class PlaybookFact(TypedDict):
    label: Annotated[str, Describe("What the fact is about, as its Run page labels it.")]
    value: Annotated[str, Describe("The fact in the words its Run page says it in.")]


class PlaybookRecord(PlaybookRow):
    """One playbook whole: its row, and what its Run page states of it."""

    facts: Annotated[
        list[PlaybookFact],
        Describe("What its Run page states of it, each fact by its label, such as where it runs and its timeout."),
    ]


class ScanChange(TypedDict):
    playbook: Annotated[
        str, Describe("The playbook by the key adopting or rejecting it alone takes: its id, or its sidecar.")
    ]
    title: Annotated[str, Describe("Its name in HQ.")]
    change: Annotated[str, Describe("How the scan changes it: added, changed or removed.")]
    refused: Annotated[list[str], Describe("Each reason HQ will not adopt its change; empty when it can.")]


class ScanResult(TypedDict):
    """One scan of the playbooks' repository: the commit it read and what it found there."""

    id: Annotated[int, Describe("The scan result's id.")]
    revision: Annotated[str, Describe("The commit it read, by its full id.")]
    branch: Annotated[str, Describe("The branch that commit is on.")]
    author: Annotated[str, Describe("Who authored it, as GitHub names them; empty when it said no one.")]
    read_at: Annotated[str | None, Describe("When HQ read it, an ISO 8601 date-time.")]
    adopted: Annotated[
        bool,
        Describe("True when every playbook in it is adopted as read, or rejected, so adopting it changes nothing."),
    ]
    changes: Annotated[
        list[ScanChange],
        Describe("Each playbook whose change waits, neither adopted nor rejected, in the order of their titles."),
    ]
    refused: Annotated[list[str], Describe("Each reason HQ will not adopt it; empty when it can.")]
    widens: Annotated[list[str], Describe("Each way adopting it lets a run do more than it may now.")]
    pending: Annotated[
        bool, Describe("Whether it waits for an operator to adopt or reject it in HQ. An agent can't decide it.")
    ]


def _manifests() -> tuple[OperationManifest, ...]:
    return tuple(automation_runs.operation_registry().values())


def _row(manifest: OperationManifest, titles: dict[str, str]) -> PlaybookRow:
    return {
        "playbook": manifest.id,
        "title": automation_runs.run_title(manifest.id, titles),
        "capability": automation_runs.capability_name(manifest.id),
        "effect": manifest.effect,
        "readings": list(manifest.readings),
        "reachable": list(reachable(manifest)),
    }


def _fact(fact: Fact) -> PlaybookFact:
    # A fact that names machines draws each as its link, so its words are their names.
    said = fact.value
    return {"label": str(fact.label), "value": ", ".join(map(str, said)) if isinstance(said, Listed) else str(said)}


def list_playbooks(**_caller: Principal) -> ResourceCollection:
    """Every adopted playbook, in the catalog's order."""

    titles = automation_adoption.playbook_titles()
    return page_of([_row(manifest, titles) for manifest in _manifests()])


def get_playbook(playbook_id: str, *, principal: Principal) -> PlaybookRecord:
    """One adopted playbook by its id, with its Run page's facts as ``principal`` reads them."""

    try:
        manifest = automation_runs.operation_registry()[playbook_id]
    except KeyError:
        raise RecordNotFound("No adopted playbook has that id.") from None
    row = _row(manifest, automation_adoption.playbook_titles())
    return {**row, "facts": [_fact(fact) for fact in playbook_about.about(manifest, principal).facts]}


def _scan(reviewed: Reviewed) -> ScanResult:
    proposal = reviewed.proposal
    return {
        "id": proposal.pk,
        "revision": proposal.revision,
        "branch": proposal.branch,
        "author": proposal.author,
        "read_at": iso(proposal.created_at),
        "adopted": reviewed.adopted,
        "changes": [
            {"playbook": change.key, "title": change.title, "change": change.change, "refused": list(change.problems)}
            for change in reviewed.changes
        ],
        "refused": list(reviewed.refused),
        "widens": list(reviewed.widens),
        "pending": reviewed.pending,
    }


def _scanned(proposal: int | None) -> ScanResult | None:
    sources = standing(proposal)
    return _scan(sources.proposal) if sources.proposal is not None else None


def list_scans() -> ResourceCollection:
    """The newest scan result, the one there is to decide on; none before the first scan."""

    newest = _scanned(None)
    return page_of([newest] if newest is not None else [])


def get_scan(scan_id: int) -> ScanResult:
    """One scan result by its id."""

    found = _scanned(scan_id)
    if found is None:
        raise RecordNotFound("No scan result has that ID.")
    return found


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            PLAYBOOKS,
            "Playbooks",
            "Every adopted playbook: the command that runs it, what it does, and the machines it can run on now.",
            Capability.READ,
            listing=ListRead(list_playbooks, EmptyQuery, PlaybookRow),
            detail=DetailRead(get_playbook),
            identifier="playbook",
            web_route=PAGE,
            pass_principal=True,
        ),
        ResourceSpec(
            SCANS,
            "Playbook scans",
            "The newest scan of your playbooks' repository, or one by its id. It says what adopting it widens; "
            "an operator adopts or rejects it in HQ.",
            Capability.READ,
            listing=ListRead(list_scans, EmptyQuery, ScanResult),
            detail=DetailRead(get_scan, example=2),
            identifier="id",
            identifier_type=RecordId,
            web_route=PAGE,
        ),
    )
