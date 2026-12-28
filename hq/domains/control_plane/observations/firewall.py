"""A server's firewall as a list in git: who may open what there, and what a
change of one path of it says (``controller/providers/firewall_list.go`` reads
it, ``firewall_change.go`` changes it)."""

from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field

from hq.platform.application.json_schemas import MESSAGE

# What the list calls a path or an end of one, and why a path is open, as the
# list's own schema holds each.
NAME = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"
NAME_KEPT = 40
# One line that opens on a letter or a digit, as the list holds it and as sent: with room for its full stop, or with it.
REASON_KEPT = 160
REASON = r"^[A-Za-z0-9][^\n]*\.$"
REASON_SENT = rf"^[A-Za-z0-9][^\n]{{0,{REASON_KEPT - 2}}}\.?$"
# The two ends every list may use that are no address of its own.
TAILNET, INTERNET = "tailnet", "internet"


class FirewallEnd(TypedDict):
    """Who asks or what is opened, by the name a server's list gives it."""

    name: str
    said: str
    """What a person calls it, as the list's names say; empty for none."""
    app: bool
    """Whether it is an app of the server, named for its folder of Compose files."""


class FirewallName(TypedDict):
    """A name a server's list may use for an end of a path."""

    name: str
    said: str
    """What a person calls it, as the list's names say; empty for none."""
    app: bool
    asks: bool
    """Whether a path may lead from it."""
    opens: bool
    """Whether a path may lead to it."""
    ports: list[int]
    """Each port of its own, which a path to it opens where the list names none."""


class FirewallPath(TypedDict):
    """One path a server's firewall lets through."""

    name: str
    leads: Literal["in", "out", "between"]
    """From elsewhere to something here, from here to another place, or between two programs here."""
    source: FirewallEnd
    target: FirewallEnd
    ports: list[int]
    """Each port it opens; empty for every port."""
    protocols: list[str]
    reason: str
    fixed: bool
    """Whether HQ needs it to work or to be reached."""


class GitFile(TypedDict):
    """A file of a repository, by the name git gives its content."""

    path: str
    object: str


class FirewallList(TypedDict):
    """A folder ``firewall/<server>/`` of the default branch: every path the machine it is named for lets through."""

    server: str
    files: list[GitFile]
    """Each file it is read from."""
    paths: list[FirewallPath]
    fault: str
    """The file that could not be read and why; empty where they were."""
    names: NotRequired[list[FirewallName]]
    """Each name a path of it may lead from or to; absent before one was read."""


@MESSAGE
class FirewallEntry(TypedDict):
    """One path as a change of a server's list says it."""

    name: Annotated[str, Field(pattern=NAME, max_length=NAME_KEPT)]
    source: Annotated[str, Field(pattern=NAME, max_length=NAME_KEPT)]
    target: Annotated[str, Field(pattern=NAME, max_length=NAME_KEPT)]
    ports: list[int]
    """Each port it opens; empty for its target's own, or for any where it leads from the tailnet to the internet."""
    protocols: list[str]
    reason: Annotated[str, Field(pattern=REASON, max_length=REASON_KEPT)]
