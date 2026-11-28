"""The status part's examples: a state as its subject declares it, and
states in a table's state column."""

lazy from dataclasses import replace

from hq.platform.core.template_parts import Example
lazy from hq.platform.application.tables import Cell, DataTable, TableColumn
lazy from hq.platform.application.tone import Urgency


def _states_in_a_cell() -> DataTable:
    """Each urgency as a pill in a table's state column, the longest over
    the note its state needs and a short one over a hyphenated word, as a
    narrow box draws them."""

    notes = {
        Urgency.NEEDS_ATTENTION: "since the example machine started",
        Urgency.URGENT: "exit-code 2",
    }
    return DataTable.of(
        "Example states",
        (
            TableColumn("Check", cell=lambda urgency: Cell(f"Example {urgency.lower()} check")),
            TableColumn(
                "State",
                kind="status",
                cell=lambda urgency: replace(
                    Cell.state(urgency),
                    lines=(Cell(notes[urgency], muted=True),) if urgency in notes else (),
                ),
            ),
        ),
        tuple(Urgency),
    )


# A state as its subject declares it, in the tone it carries.
STATUS = Example("{% status state %}", context=lambda: {"state": Urgency.NEEDS_ATTENTION})
STATUS_STATES = {
    # A pill holds one declared state on one line, the longest of them, and
    # under it the note its state needs, in a table's state column.
    "in-a-cell": Example("{% data_table table %}", context=lambda: {"table": _states_in_a_cell()}),
}
