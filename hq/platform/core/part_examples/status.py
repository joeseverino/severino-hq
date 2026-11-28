"""The status part's examples."""

lazy from dataclasses import replace

from hq.platform.core.template_parts import Example
lazy from hq.platform.application.tables import Cell, DataTable, TableColumn
lazy from hq.platform.application.tone import Urgency


def _states_in_a_cell() -> DataTable:
    """Each urgency in a state column, the longest over a long note and one
    over a hyphenated word."""

    notes = {Urgency.NEEDS_ATTENTION: "since the example machine started", Urgency.URGENT: "exit-code 2"}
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


STATUS = Example("{% status state %}", context=lambda: {"state": Urgency.NEEDS_ATTENTION})
STATUS_STATES = {
    "in-a-cell": Example("{% data_table table %}", context=lambda: {"table": _states_in_a_cell()}),
}
