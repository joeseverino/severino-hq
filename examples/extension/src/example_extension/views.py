from typing import override

from django.urls import reverse_lazy
from django.views.generic import DetailView, TemplateView
from hq_sdk.pages import PageMixin, Part, Section
from hq_sdk.tables import Cell, DataTable, Field, Listed, Row, record_link

from .models import Note


def _row(note: Note) -> Row:
    """A note by its page, and the day it was written with the slug it is filed as."""

    filed = Cell(f"filed as {note.slug}", shows="more")
    return Row((Cell.of(record_link(note)), Cell(moment=note.written_on, form="day", parts=Listed(filed))))


class IndexView(PageMixin, TemplateView):
    page_title = "Example extension"
    page_lede = "A page an extension draws from the host's primitives."

    @override
    def body(self) -> tuple[Part | None, ...]:
        notes = DataTable("Notes", (Field("Note"), Field("Written")), tuple(map(_row, Note.objects.all())))
        return (Section("Notes", notes),)


class NoteView(PageMixin, DetailView):  # type: ignore[type-arg]  # Django's generic views are not subscriptable at runtime
    model = Note
    page_lede = "One note of the example extension's."
    page_trail = (("Example extension", reverse_lazy("example_extension:index")),)

    @override
    def get_page_title(self) -> str:
        return str(self.object)

    @override
    def body(self) -> tuple[Part | None, ...]:
        return (Section("Written", Cell(moment=self.object.written_on, form="day")),)
