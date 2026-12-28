"""The shape the dashboard's figures of the estate answer in."""

from typing import Annotated, TypedDict

from ..describe import Describe


class InfrastructureFigure(TypedDict):
    id: Annotated[str, Describe("The figure's stable id, such as `hq.infrastructure.machines`.")]
    label: Annotated[str, Describe("What it counts, as the dashboard heads it.")]
    value: Annotated[str, Describe("The figure as a page shows it, such as `3` or `24 days`.")]
    detail: Annotated[str, Describe("A line under it, such as how many are offline; empty for none.")]
    status: Annotated[str, Describe("`attention` when it needs a look; empty otherwise.")]
    url: Annotated[str, Describe("The page that lists what it counts, or of the one thing it is about.")]
