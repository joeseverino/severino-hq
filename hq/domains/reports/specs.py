"""The reports domain's commands, declared on its domain in application/host_sections.py."""

from hq.platform.application.contracts import Effect
from hq.platform.application.integration_specs import CapabilitySpec
from hq.platform.application.security import Capability

from .services import YEAR_SUMMARY, YearSummaryCommand, export_year_summary


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        # A read that records itself: each export is written to the audit log,
        # so it changes nothing and takes no idempotency key.
        CapabilitySpec(
            YEAR_SUMMARY,
            "One year's expenses, projects, writeups, docs and assets bought, as Markdown or JSON.",
            Effect.READ,
            Capability.READ,
            YearSummaryCommand,
            export_year_summary,
            execution_notes=("Name only the docs the caller may read.", "Record the export in the audit log."),
            label="Export a year summary",
            verb="Export",
            # Each file it is exported as, worded as the page offers it.
            variants=(("json", "JSON"), ("md", "Markdown")),
        ),
    )
