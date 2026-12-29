"""The Caddy files that wait to be approved, as whoever approves them names what they read."""

from collections.abc import Iterable

from pydantic import Field

from .record_errors import RecordConflict

# How a command names the Caddy files its caller read (``contents``).
READ = Field(pattern=r"^([0-9a-f]{40}( [0-9a-f]{40})*)?$", title="Caddy files")


def contents(waits: Iterable[str]) -> str:
    """The Caddy files that wait, each as its server and their content ("edge-01 3f2a…"), by content alone."""

    return " ".join(sorted({each.partition(" ")[2] for each in waits}))


def held_to(read: str, waits: Iterable[str]) -> None:
    """Refuse an approval of the Caddy files ``read`` where those are not exactly what ``waits``."""

    if read != (named := contents(waits := [*waits])):
        raise RecordConflict(
            "Changed Caddy files wait to be approved with this. Read them, then send their names in `caddyfiles`."
            if named
            else "No Caddy files wait for this now. Read the preview again.",
            details={"caddyfiles": waits},
        )
