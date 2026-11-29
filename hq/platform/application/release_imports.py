"""A release report the Mac wrote before HQ kept its own, imported as that
release's snapshot (docs/Deployment.md, "The releases before HQ kept them").

The report names its commit by 8 to 12 characters and no time it went live,
so its whole commit and its commit's time come from GitHub's reading of the
release, else from the call, which a checkout resolves. A release HQ already
kept stays as it was first kept, so an import never replaces a snapshot HQ
took itself, and importing a report again changes nothing.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Final, Literal, TypedDict

from django.db import transaction
from pydantic import Field

from hq.domains.control_plane.observations.host import DRIFT_UNIT
from hq.platform.core.models import ReleaseSnapshot

from .answer_fields import CallMessage
from .command_fields import Describe, RequiredText
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import InputError, PolicyError, RecordNotFound
from .records.saves import Created
from .release_reports import Kind, NotAReport, parse
from .release_snapshots import ReleaseReadings, UnitRun, keep
from .releases import RELEASES, held
from .security import Capability, Principal
from .stored_columns import Between
lazy from .moments import moment

IMPORT = "release.import"
# What the report field holds, beyond any string: a file ``parse`` reads, which
# the schema names as its format, so a valid call is drawn from ``EXAMPLES``.
REPORT_FORMAT = "hq-release-report"
# The longest report the Mac wrote is under 20 KB.
MOST_BYTES = 256 * 1024
NOT_A_REPORT: Final = "The file is not a release report the Mac wrote."
ANOTHER: Final = "The commit the call names is not the report's release."
UNTIMED: Final = (
    "A commit the call names needs its time, which `git show -s --format='%H%n%cI%n%s' <commit>` in a checkout of"
    " HQ gives with it."
)
UNPLACED: Final = (
    "GitHub's reading of HQ's releases does not hold the report's release, and the call names no commit for it:"
    " `git show -s --format='%H%n%cI%n%s' <commit>` in a checkout of HQ gives its whole commit, its time and its"
    " subject."
)


@dataclass(frozen=True, slots=True)
class ImportReportCommand:
    markdown: Annotated[
        RequiredText,
        Field(max_length=MOST_BYTES, json_schema_extra={"contentMediaType": "text/markdown", "format": REPORT_FORMAT}),
        Describe("The report's file, as the Mac wrote it."),
    ]
    commit: Annotated[
        str,
        Field(pattern=r"^([0-9a-f]{40})?$"),
        Between((ANOTHER, UNTIMED)),
        Describe("Its release's whole commit, for one GitHub's reading of the releases no longer holds."),
    ] = ""
    committed_at: Annotated[
        datetime | None,
        Between((UNTIMED,)),
        Describe("That commit's time, an ISO 8601 date-time, where it names the commit."),
    ] = None
    subject: Annotated[str, Field(max_length=200), Describe("That commit's subject line.")] = ""


class ReportImported(TypedDict):
    """The release the report was kept as, and whether this call kept it."""

    ok: Literal[True]
    created: Created
    commit: Annotated[str, Describe("The commit of the release it is of, whole.")]
    message: CallMessage


def _placed(command: ImportReportCommand, release: str) -> tuple[str, datetime, str]:
    """The release's whole commit, when it went live and its subject: the
    call's where it names them, else GitHub's reading's."""

    if command.commit:
        if not command.commit.startswith(release):
            raise PolicyError(ANOTHER, details={"commit": [command.commit], "release": [release]})
        if command.committed_at is None:
            raise PolicyError(UNTIMED, details={"committed_at": [command.commit]})
        return command.commit, command.committed_at, command.subject
    deployment = held().find(release)
    went = moment(deployment.get("ended_at")) or moment(deployment.get("created_at")) if deployment else None
    if deployment is None or went is None:
        raise RecordNotFound(UNPLACED, details={"commit": [release]})
    return str(deployment["sha"]), went, command.subject or str(deployment.get("subject") or "")


@transaction.atomic
def import_report(command: ImportReportCommand, *, principal: Principal) -> ReportImported:
    """The ``release.import`` capability, which authorizes it."""

    del principal
    try:
        report = parse(command.markdown)
    except NotAReport as refused:
        raise InputError(NOT_A_REPORT, details={"markdown": [str(refused)]}) from refused
    commit, went, subject = _placed(command, report.release)
    production = report.kind == Kind.HISTORY
    taken = ReleaseReadings(
        went_live_at=went,
        subject=subject,
        imported=report,
        **(
            {
                "memory": report.memory,
                "memory_basis": "anon" if report.memory is not None else "",
                "memory_peak": report.memory_peak,
                "cpu_time": report.cpu_time,
                "failed": report.failed,
                "units": (UnitRun(unit=DRIFT_UNIT, status=report.drift_said),) if report.drift_said else (),
            }
            if production
            else {}
        ),
    )
    created = not ReleaseSnapshot.objects.filter(commit=commit).exists()
    keep(commit, taken)
    return {
        "ok": True,
        "created": created,
        "commit": commit,
        "message": f"Release {commit[:7]}'s report is kept."
        if created
        else f"Release {commit[:7]} was already kept; nothing changed.",
    }


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            IMPORT,
            "Keep a release report the Mac wrote as its release's readings, for a release HQ kept none of. "
            "A release HQ kept stays as it was kept.",
            Effect.REMOTE_WRITE,
            Capability.MANAGE_INFRASTRUCTURE,
            ImportReportCommand,
            import_report,
            subject_resource=RELEASES,
            execution_notes=(
                "Refuse a file that is not a release report.",
                "Take its whole commit and time from GitHub's reading of the release, else from the call.",
                "Keep it unless HQ already kept that release.",
            ),
            label="Import a release report",
            verb="Import",
        ),
    )
