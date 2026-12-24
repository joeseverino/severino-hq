"""One of HQ's playbook workers, absent: never seen once a playbook source exists, or not seen within its timer's interval.

The read profile's worker absent, no scan is asked for and each run is
refused; another profile's, each run as that profile is. This says how to
set the worker up, in docs/Deployment.md's order, since HQ cannot read why
the host declined to start one.
"""

from .findings.model import Finding, FindingEstate, FindingRule, Follows, Level, matter_key, opens
from .findings.steps import ByHand, Do, Why, Yours
from .findings.unit import HQ_HOST, WORKER_READ, follows_unit, stopped_reporting
from .security import Principal
from .tone import Tone
lazy from .automation_runs import READ_PROFILE
lazy from .automation_workers import ProfileWorker, profile_workers
lazy from .findings.told import Told
lazy from .problems import About, problems_of
lazy from .routes import reverse

RULE = "automation-worker-absent"
# The unit that starts the worker on HQ's machine (deploy/systemd).
AUTOMATION_UNIT = "severino-hq-automation.service"
# The host's configuration.
HOST_CONFIGURATION = "/etc/severino-hq/host.json"

# As deploy/host.example.json shows it: the grant is one of the file's own,
# and reads that repository's contents.
_ENTRY = (
    ByHand("Open configuration", f"sudoedit {HOST_CONFIGURATION}", Why.FIRST_INSTALL),
    Do(
        "Add this, naming the repository your playbooks are in and, for a private one, the grant that reads it",
        value='"automation": {"repository": "OWNER/REPOSITORY", "grant": "GRANT"}',
        label="Add automation entry",
    ),
)
_START = ByHand("Start worker", f"sudo {HQ_HOST} automation", Why.FIRST_INSTALL)


def worker_problems(principal: Principal) -> tuple[Told, ...]:
    """That one of HQ's playbook workers is absent, as each open problem
    ``principal`` may read, for a page about a playbook's work
    (``partials/_problems.html``). It is about no record with a page, so it is
    found by its queue item's key (``findings.fold.finding_key``)."""

    keys = tuple(matter_key(RULE, "", worker.profile) for worker in profile_workers())
    return problems_of(About(keys=keys), principal)


def _absent(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each profile's worker absent."""

    absent = (_worker_absent(estate, worker) for worker in profile_workers() if worker.standing.absent)
    return tuple(sorted(absent, key=lambda finding: finding.said))


def _read_worker(finding: Finding, _estate: FindingEstate) -> tuple[str, ...]:
    """The read profile's worker absent, by its key, which leaves every other profile's waiting."""

    return () if finding.part == READ_PROFILE else (matter_key(RULE, "", READ_PROFILE),)


_NEVER_REPORTED = Level(Tone.ATTENTION, "playbooks are not set up, or one profile's worker has never reported")
_STOPPED = Level(Tone.SERIOUS, "playbooks stopped reporting, or one profile's worker did")


def _worker_absent(estate: FindingEstate, worker: ProfileWorker) -> Finding:
    # The page whose scans and runs it holds, where its setup is shown.
    playbooks = opens("Open playbooks", reverse("control_plane:playbooks"))
    read = worker.profile == READ_PROFILE
    named = "Playbooks" if read else f"The {worker.profile} playbook worker"
    seen_at = worker.standing.seen_at
    if seen_at is None:
        return Finding(
            part=worker.profile,
            read_capabilities=WORKER_READ,
            crossed=_NEVER_REPORTED,
            claim="Playbooks are not set up" if read else f"{named} has never reported",
            evidence=(("Last seen", "never"),),
            steps=(*_ENTRY, _START) if read else (_START,),
            primary=playbooks,
        )
    return stopped_reporting(
        estate,
        seen_at,
        unit=AUTOMATION_UNIT,
        part=worker.profile,
        claim=f"{named} stopped reporting",
        crossed=_STOPPED,
        primary=playbooks,
    )


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        RULE,
        "Playbooks not reporting",
        (_NEVER_REPORTED, _STOPPED),
        _absent,
        gathered=True,
        remedy=Yours(
            Do(
                f"Add an automation entry to {HOST_CONFIGURATION}, then run {HQ_HOST} automation as root.",
                label="Add automation entry",
            ),
            "HQ cannot change its own machine's setup.",
        ),
        follows=(Follows(RULE, _read_worker, quiet=True), *follows_unit(lambda _finding: AUTOMATION_UNIT)),
    ),
)
