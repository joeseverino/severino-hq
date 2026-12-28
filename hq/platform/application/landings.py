"""What a change HQ makes in git says there: the description of its pull request, and of the commit it is merged as.

Short Markdown a person reads on a phone, composed as the change is claimed. A
kind declares what its changes say (``ProviderSpec.lands``); who asked, who
approved and where HQ shows it are said here, the same for every kind.
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.providers import PROVIDERS

from .history import asked_by
from .instance_rows import Move
from .section_declarations import load
from .sequences import named
from .site import site_url

# What opens a mention, a reference a closing keyword takes, an address, or a
# command to skip checks, wherever GitHub reads it.
_OPENS = re.compile(r"@|#|://|\[|\bGH-", re.IGNORECASE)
_ZERO_WIDTH_SPACE = "\N{ZERO WIDTH SPACE}"


class Landing(NamedTuple):
    """What one change says of itself: each thing it changes, why, and what it can break in HQ's own words."""

    moves: tuple[Move, ...]
    reason: str = ""
    breaks: str = ""


def _inert(value: str) -> str:
    """``value`` as data in a line of Markdown and of a commit's message.

    GitHub formats no text within backticks, which holds a description. It
    documents no such thing of a commit's message, where a closing keyword
    acts too, so what would open one is also split by a space of no width.
    """

    said = _OPENS.sub(lambda opens: opens[0] + _ZERO_WIDTH_SPACE, " ".join(value.split()))
    # A span is fenced by more backticks than it holds (CommonMark, "Code spans").
    fence = "`" * (max(map(len, re.findall("`+", said)), default=0) + 1)
    pad = " " if said.startswith("`") or said.endswith("`") else ""
    return f"{fence}{pad}{said}{pad}{fence}"


def _moved(move: Move) -> str:
    sides = dict.fromkeys(each for each in (move.before, move.after) if each)
    return f"- {move.what}: {' to '.join(map(_inert, sides))}"


def landing_body(work: OperationRequest) -> str:
    """What the change ``work`` makes in git says there."""

    if work.resource is None:
        raise ValueError("The record of this change is gone.")
    says: Callable[[OperationRequest], Landing] = load(PROVIDERS[work.resource.kind].lands)
    landing = says(work)
    reason = landing.reason or work.reason
    lines = [_moved(move) for move in landing.moves]
    # One the change itself writes is among its lines already.
    if reason and not any(reason in (move.before, move.after) for move in landing.moves):
        lines.append(f"- Reason: {_inert(reason)}")
    who, row = asked_by(OperationRequest, (work,)).get(str(work.pk)), work.instance
    spec = named(row.workflow) if row is not None else None
    parts = (
        "\n".join(filter(None, (*lines, landing.breaks))),
        f"Requested by {_inert(who.words)}" if who else "",
        f"In HQ: {site_url(spec.url(row))}" if spec is not None and row is not None else "",
    )
    return "\n\n".join(filter(None, parts))
