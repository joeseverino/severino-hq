from typing import override

from django.views.generic import TemplateView

from hq_sdk.outbound import ask
from hq_sdk.pages import Band, PageMixin, Part, Section
from hq_sdk.tables import Cell, DataTable, Fact, Field, Listed, Row
from hq_sdk.ui import Counted
from hq_sdk.web import CapabilityRequiredMixin

from .outbound import ARCHIVED, LOOKUP, NOTES, stored


def _note(slug: str) -> Row:
    """A note, what the registry lists for it, and the control that asks for it to be read again."""

    entries = stored(slug)
    listed = Cell(parts=Listed(*map(Cell, entries)), fit=True) if entries else Cell("Not looked up", muted=True)
    return Row((Cell(slug, readout=True), listed), asks=(ask(LOOKUP, slug, compact=True),))


class IndexView(PageMixin, CapabilityRequiredMixin, TemplateView):
    """What is stored, and the control that asks for it to be read again. The
    view reaches nothing outside the process."""

    required_capability = "notes.read"
    page_title = "Example Notes"
    page_lede = "A minimal plugin composed entirely from the HQ UI contract."

    @override
    def body(self) -> tuple[Part | None, ...]:
        held = Fact(Counted(len(NOTES), "Note"), detail="Two notes and an archived one")
        notes = tuple(_note(slug) for slug in (*NOTES, ARCHIVED))
        listed = DataTable("Notes", (Field("Note", kind="identifier"), Field("The registry lists")), notes)
        return (
            Section("Notes summary", Band((held,), "large")),
            Section("Notes", listed, lede="An example note is looked up in the registry."),
        )
