"""Each shared part's examples, which its ``Part`` names as its ``example``
and ``states`` where they would crowd the module it is declared in. The
component catalog draws each as an entry of its own (`docs/Development.md`).

An example's context is built only as the catalog draws it, so loading a
part's examples builds nothing of HQ's records."""

from typing import Any, override

from hq.platform.core.template_parts import Example
lazy from hq.platform.application.drawings import Dot, Dots
lazy from hq.platform.application.tables import Cell, DataTable, Fact, Field, Row
lazy from hq.platform.application.tone import Tone

# A section's body of facts, which an example that is about its frame fills it
# with: a narrow one's two, one naming a thing of its own, and a long one's.
NARROW = "{% facts items=filled.narrow %}"
NAMED = "{{% facts items=filled.named.{} %}}"
NUMBERED = "{{% facts items=filled.numbered|slice:':{}' %}}"


class Framed(Example):
    """An example about a frame, its sections filled with short facts."""

    @override
    def given(self) -> dict[str, Any]:
        filled = {
            "narrow": (Fact("Example name", "example-01"), Fact("Example state", "Online")),
            "named": [(Fact("Example name", f"example-{n + 10}"),) for n in range(8)],
            "numbered": tuple(Fact(f"Example fact {n}", f"example-{n:02}") for n in range(1, 25)),
        }
        return {"filled": filled, **super().given()}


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
    """Ten hosts, one in each way a dot is drawn beside the healthy, each leading to its page."""

    stands = {3: Tone.ATTENTION, 6: Tone.SERIOUS, 7: Tone.NEUTRAL}

    return Dots(
        tuple(
            Dot(
                filled=index != 9,
                tip=f"example-{index:02}",
                url=f"/example/hosts/{index}/",
                tone=stands.get(index, Tone.GOOD),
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
