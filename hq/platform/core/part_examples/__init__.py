"""Each shared part's examples, which its ``Part`` names as its ``example``
and ``states`` where they would crowd the module it is declared in. The
component catalog draws each as an entry of its own (`docs/Development.md`).

An example's context is built only as the catalog draws it, so loading a
part's examples builds nothing of HQ's records."""

from typing import Any

from django.utils import timezone

lazy from hq.platform.application.drawings import Dot, Dots
lazy from hq.platform.application.tables import Cell, DataTable, Field, Row

# The moment every example is drawn at, and its times are told from, so a
# time a part counts from now draws the same between two renders.
DRAWN_AT = timezone.now()


def pairs(*of: tuple[str, str]) -> str:
    """A section's body of short pairs, which an example that is about its frame fills it with."""

    return (
        '{% list kind="labeled" %}'
        + "".join(f"<li><span>{name}</span> {said}</li>" for name, said in of)
        + "{% endlist %}"
    )


def numbered(count: int) -> str:
    return pairs(*((f"Example fact {n}", f"example-{n:02}") for n in range(1, count + 1)))


# A narrow section's body.
NARROW = pairs(("Example name", "example-01"), ("Example state", "Online"))


def runs() -> Dots:
    """The last six runs of a piece of work, oldest first, each leading to its run."""

    return Dots(
        tuple(
            Dot(filled=done, tip=f"Example run {index}: {'done' if done else 'failed'}", url=f"/example/runs/{index}/")
            for index, done in enumerate((True, True, False, True, False, True), 1)
        ),
        ordered=True,
    )


def hosts() -> Dots:
    """Ten hosts, three of them offline and one nothing reads, each leading to its page."""

    return Dots(
        tuple(
            Dot(
                filled=None if index == 7 else index % 3 != 0, tip=f"example-{index:02}", url=f"/example/hosts/{index}/"
            )
            for index in range(1, 11)
        )
    )


def table(
    label: str, columns: tuple[str | Field[Any], ...], *rows: tuple[str | Cell, ...], **options: Any
) -> DataTable:
    """An example's table, declared: each column a heading's words or a
    ``Field``, each row its cells as words or ``Cell``s."""

    return DataTable(
        label,
        tuple(Field(column) if isinstance(column, str) else column for column in columns),
        tuple(Row(tuple(cell if isinstance(cell, Cell) else Cell(cell) for cell in row)) for row in rows),
        **options,
    )
