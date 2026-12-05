"""Canonical report exports shared by the web and every machine door."""

from dataclasses import dataclass
from datetime import MAXYEAR, MINYEAR
from typing import Annotated, Literal, TypedDict

from pydantic import Field

from hq.domains.reports import exports
from hq.platform.application.command_fields import Describe
from hq.platform.application.security import Principal
from hq.platform.application.sensitivity import readable_records
from hq.platform.application.titled import Titled
from hq.platform.core import bindings
from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog

# Taking an export away is a read, recorded whichever door hands it over.
EXPORT = Titled("report.export", "Exported a report")
YEAR_SUMMARY = "report.year_summary.export"

# What a year summary is exported as, by the file's own extension.
type ExportFormat = Annotated[Literal["md", "json"], Describe("", api="Markdown (`md`) or JSON (`json`).")]


@dataclass(frozen=True, slots=True)
class YearSummaryCommand:
    """The year to summarize, and the file it is exported as."""

    year: Annotated[
        int,
        Field(ge=MINYEAR, le=MAXYEAR, title="Year"),
        Describe("", api="The year to summarize.", examples=(2026,)),
    ]
    format: Annotated[ExportFormat, Field(title="Format")] = "md"


class YearSummary(TypedDict):
    """One year's summary as the file it is exported as."""

    ok: Literal[True]
    filename: Annotated[str, Describe("The file's name, its year and format in it.")]
    format: ExportFormat
    content: Annotated[str, Describe("The file's text: its expenses, projects, writeups, docs and assets bought.")]


def export_year_summary(command: YearSummaryCommand, *, principal: Principal) -> YearSummary:
    """One year's summary as a file, naming only the docs ``principal`` may read."""

    render = exports.year_summary_markdown if command.format == "md" else exports.year_summary_json
    body = render(command.year, documentation=readable_records(principal))
    filename = f"year-summary-{command.year}.{command.format}"
    exported(filename, body, principal=principal)
    return {"ok": True, "filename": filename, "format": command.format, "content": body}


def exported(filename: str, body: str, *, principal: Principal) -> None:
    """Record that ``principal`` took ``filename`` away: the one record of an
    export, whichever door handed it over."""

    with bindings.audit_operation(operation=EXPORT, principal=principal):
        record_event(
            action=AuditLog.Action.EXPORTED,
            type_label="Export",
            message=f"Generated export: {filename}",
            metadata={"filename": filename, "bytes": len(body.encode("utf-8"))},
        )
